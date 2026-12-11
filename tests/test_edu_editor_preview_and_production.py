"""End-to-end production, FFmpeg rendering, duration accuracy, and snapshot immutability tests."""
import json
import os
import subprocess

import tempfile

import imageio_ffmpeg
from PIL import Image
from sqlalchemy import event

from app import app
from models import CreditLedger, EduProductionJob, EduProject, User, UserContent, db
from services.edu_editor import (
    approve_project_for_production,
    create_edu_project_from_script,
    save_edu_project,
    submit_approved_project_for_production,
    estimate_educational_production_cost,
    build_project_snapshot,
)
from services.instructional_video import probe_media_duration, run_pending_instructional_video_jobs


RENDER_SCRIPT = """Course: Practical Physics
Lesson: Simple Electric Circuits

SCENE 1 — Battery & Voltage
Visual Direction: Clean circuit diagram showing battery voltage source.
On-Screen Callout: 12V DC Source
[Voiceover - English (EN)]: "A battery pushes electric charge through the circuit."

SCENE 2 — Load & Switch
Visual Direction: Lamp lighting up when the circuit switch closes.
On-Screen Callout: Closed Loop = Current Flows
[Voiceover - English (EN)]: "Closing the switch completes the loop and lights the lamp."
"""

FAL_RENDER_SCRIPT = """Course: Practical Physics
Lesson: Demonstrating Electrical Circuits

SCENE 1 — Measuring Battery Voltage
Visual Direction: A technician demonstrates measuring voltage across a battery with a handheld meter.
On-Screen Callout: Measure battery voltage
[Voiceover - English (EN)]: "The technician measures the voltage across the battery."

SCENE 2 — Operating the Switch
Visual Direction: A student operates a switch and watches the lamp illuminate in a real circuit.
On-Screen Callout: Close the switch
[Voiceover - English (EN)]: "The student closes the switch and the lamp turns on."
"""


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_real_ffmpeg_render_from_approved_edited_snapshot_and_immutability(monkeypatch):
    """Edit scenes/subtitles/durations/media, approve, produce real 1080p MP4 via queue worker."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        # Prepare deterministic 3.5s audio via FFmpeg so we test real audio + subtitles + video mastering
        def fake_tts(text, voice="en-NG-AbeoNeural"):
            out_wav = os.path.join(tmp, f"tts_{abs(hash(text)) % 100000}.wav")
            subprocess.run(
                [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-ac", "2", "-t", "3.0", out_wav],
                check=True, capture_output=True,
            )
            return out_wav

        monkeypatch.setattr("services.instructional_video._synthesize_tts_to_mp3", fake_tts)

        with app.app_context():
            director = User(username="render_dir", email="renderdir@afrigen.com", password="x", plan="director", credits=50)
            db.session.add(director)
            db.session.commit()
            uid = director.id

            project = create_edu_project_from_script(
                user_id=uid,
                raw_script=RENDER_SCRIPT,
                prompt="Explain electric circuits",
                language_mode="en",
                visual_mode="demonstration",
                voice_id="en-NG-AbeoNeural",
                target_duration_minutes=1,
            )

            # Upload/save a real still image for Scene 1 and edit Scene 1 + Scene 2 durations & subtitles
            img_path = os.path.join("static", "uploads", "edu_editor", str(uid), "test_circuit.png")
            os.makedirs(os.path.dirname(img_path), exist_ok=True)
            Image.new("RGB", (1280, 720), (16, 48, 92)).save(img_path)

            from models import EduSceneAsset
            custom_asset = EduSceneAsset(
                project_id=project.id,
                scene_id=project.scenes[0].id,
                user_id=uid,
                asset_kind="image",
                source_type="uploaded",
                url=f"/static/uploads/edu_editor/{uid}/test_circuit.png",
                thumbnail_url=f"/static/uploads/edu_editor/{uid}/test_circuit.png",
                title="Custom Circuit Diagram",
            )
            db.session.add(custom_asset)
            db.session.flush()

            save_edu_project(
                project,
                uid,
                {
                    "scenes": [
                        {
                            "id": project.scenes[0].id,
                            "title": "Edited Scene One Title",
                            "duration_seconds": 4.0,
                            "transition_type": "fade",
                            "transition_duration": 0.4,
                            "active_asset_id": custom_asset.id,
                            "subtitles": [{"id": "s1c1", "lang": "en", "start": 0.2, "end": 3.5, "text": "Edited Subtitle One"}],
                        },
                        {
                            "id": project.scenes[1].id,
                            "title": "Edited Scene Two Title",
                            "duration_seconds": 4.5,
                            "transition_type": "cut",
                            "transition_duration": 0.0,
                            "subtitles": [{"id": "s2c1", "lang": "en", "start": 0.2, "end": 4.0, "text": "Edited Subtitle Two"}],
                        },
                    ]
                },
                save_type="manual",
                client_revision=project.revision,
            )

            approve_project_for_production(project, uid)
            ok, info = submit_approved_project_for_production(
                app, project, uid, idempotency_key="real-render-idem-1", sync=False,
                approved_credit_cost=estimate_educational_production_cost(build_project_snapshot(project))["total_credits"],
            )
            assert ok is True
            edu_job_id = info["edu_job_id"]
            uc_id = info["job_id"]

            # Mutate the live project AFTER queueing — the worker must still render the frozen snapshot!
            save_edu_project(
                project,
                uid,
                {"scenes": [{"id": project.scenes[0].id, "title": "POST-SUBMIT MUTATION"}]},
                save_type="autosave",
                client_revision=project.revision,
            )

            # Execute queue worker
            assert run_pending_instructional_video_jobs() is True

            db.session.expire_all()
            prod_job = db.session.get(EduProductionJob, edu_job_id)
            uc = db.session.get(UserContent, uc_id)
            assert prod_job.status == "ready"
            assert uc.status == "ready"
            outputs = json.loads(prod_job.outputs_json or "{}")
            en_url = outputs["en"]
            local_mp4 = en_url.lstrip("/").replace("/", os.sep)
            assert os.path.isfile(local_mp4)
            assert os.path.getsize(local_mp4) > 20_000

            # Probe rendered MP4 video/audio streams & duration (~8.5s total = 4.0 + 4.5)
            probe = subprocess.run([ffmpeg_exe, "-i", local_mp4], capture_output=True, text=True)
            assert "1920x1080" in probe.stderr
            assert "30 fps" in probe.stderr
            assert "Video: h264" in probe.stderr
            assert "48000 Hz" in probe.stderr
            assert "aac" in probe.stderr
            actual_dur = probe_media_duration(local_mp4, ffmpeg_exe=ffmpeg_exe)
            assert 7.8 <= actual_dur <= 9.5

            # Verify immutable snapshot retained the approved title, not post-submit mutation
            snap = json.loads(prod_job.approved_snapshot_json)
            assert snap["scenes"][0]["title"] == "Edited Scene One Title"

            # Cleanup rendered output artifact from static dir
            try:
                os.remove(local_mp4)
                os.remove(img_path)
            except OSError:
                pass


def test_failed_hybrid_production_refunds_credits_once(monkeypatch):
    with app.app_context():
        director = User(username="fail_dir", email="faildir@afrigen.com", password="x", plan="director", credits=100)
        db.session.add(director)
        db.session.commit()
        uid = director.id

        project = create_edu_project_from_script(
            user_id=uid, raw_script=FAL_RENDER_SCRIPT, language_mode="en", target_duration_minutes=1
        )
        approve_project_for_production(project, uid)
        ok, info = submit_approved_project_for_production(
            app, project, uid, idempotency_key="fail-render-idem-1", sync=False,
            approved_credit_cost=estimate_educational_production_cost(build_project_snapshot(project))["total_credits"],
        )
        assert ok is True
        quote = estimate_educational_production_cost(build_project_snapshot(project))
        assert quote["fal_credits"] > 0
        assert db.session.get(User, uid).credits == 100 - quote["fal_credits"]  # FAL scene costs charged; finishing fee deferred

        monkeypatch.setattr("services.educational_video_gen.is_educational_fal_enabled", lambda: False)
        monkeypatch.setattr(
            "services.instructional_video._generate_demonstration_scene_video",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Simulated FFmpeg failure")),
        )
        assert run_pending_instructional_video_jobs() is False

        db.session.expire_all()
        assert db.session.get(User, uid).credits == 100  # Refunded back to the original balance.
        job = db.session.get(EduProductionJob, info["edu_job_id"])
        content = db.session.get(UserContent, info["job_id"])
        metadata = json.loads(content.content_metadata or "{}")
        refund_reason = f"Educational Studio refund [job:{content.id}]"
        refund_ledger = CreditLedger.query.filter_by(user_id=uid, reason=refund_reason).first()
        observed = {
            "job_status": job.status,
            "job_credit_refunded": job.credit_refunded,
            "content_credit_refunded": metadata.get("credit_refunded"),
            "refund_ledger_exists": refund_ledger is not None,
            "refund_ledger_delta": refund_ledger.delta if refund_ledger else None,
        }
        assert (
            job.status == "failed"
            and job.credit_refunded is True
            and metadata.get("credit_refunded") is True
            and refund_ledger is not None
            and refund_ledger.delta == quote["fal_credits"]
        ), f"Refund state diverged after queue cleanup: {observed}"
        assert db.session.get(User, uid).credits == 100
        assert metadata["credit_fal_cost"] == quote["fal_credits"]
        assert metadata["credit_finishing_charged"] is False
        assert CreditLedger.query.filter_by(
            user_id=uid, reason=f"Educational Studio finishing fee [job:{job.id}]"
        ).count() == 0

        # Replaying failure reconciliation is idempotent and keeps all records aligned.
        from services.instructional_video import _refund_script_studio_job
        assert _refund_script_studio_job(content, metadata) is False
        content.content_metadata = json.dumps(metadata)
        db.session.commit()
        db.session.expire_all()
        assert db.session.get(User, uid).credits == 100
        assert CreditLedger.query.filter_by(user_id=uid, reason=refund_reason).count() == 1
        assert db.session.get(EduProductionJob, info["edu_job_id"]).credit_refunded is True


def test_failed_production_without_fal_scenes_refunds_duration_price(monkeypatch):
    with app.app_context():
        director = User(username="no_debit_dir", email="no-debit@afrigen.com", password="x", plan="director", credits=30)
        db.session.add(director)
        db.session.commit()
        uid = director.id
        project = create_edu_project_from_script(
            user_id=uid, raw_script=RENDER_SCRIPT, language_mode="en",
            visual_mode="demonstration", target_duration_minutes=1,
        )
        approve_project_for_production(project, uid)
        quote = estimate_educational_production_cost(build_project_snapshot(project))
        assert quote["fal_credits"] == quote["total_credits"] == 10
        assert quote["finishing_fee"] == 0
        ok, info = submit_approved_project_for_production(
            app, project, uid, idempotency_key="no-debit-failure", sync=False,
            approved_credit_cost=quote["total_credits"],
        )
        assert ok is True
        assert db.session.get(User, uid).credits == 20  # 10 credits charged for the selected minute

        monkeypatch.setattr("services.educational_video_gen.is_educational_fal_enabled", lambda: False)
        monkeypatch.setattr(
            "services.instructional_video._generate_demonstration_scene_video",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Simulated render failure")),
        )
        assert run_pending_instructional_video_jobs() is False

        db.session.expire_all()
        job = db.session.get(EduProductionJob, info["edu_job_id"])
        content = db.session.get(UserContent, info["job_id"])
        metadata = json.loads(content.content_metadata or "{}")
        assert db.session.get(User, uid).credits == 30  # The 10-credit production debit was refunded once
        assert job.credit_refunded is True
        assert metadata["credit_refunded"] is True
        refund = CreditLedger.query.filter_by(
            user_id=uid, reason=f"Educational Studio refund [job:{content.id}]"
        ).one()
        assert refund.delta == 10
        assert CreditLedger.query.filter_by(
            user_id=uid, reason=f"Educational Studio finishing fee [job:{job.id}]"
        ).count() == 0


def test_successful_production_charges_duration_price_once(monkeypatch):
    with app.app_context():
        director = User(username="success_dir", email="success@afrigen.com", password="x", plan="director", credits=60)
        db.session.add(director)
        db.session.commit()
        uid = director.id
        project = create_edu_project_from_script(
            user_id=uid, raw_script=FAL_RENDER_SCRIPT, language_mode="en",
            target_duration_minutes=1,
        )
        approve_project_for_production(project, uid)
        quote = estimate_educational_production_cost(build_project_snapshot(project))
        assert quote["fal_credits"] > 0
        ok, info = submit_approved_project_for_production(
            app, project, uid, idempotency_key="success-finish-once", sync=False,
            approved_credit_cost=quote["total_credits"],
        )
        assert ok is True
        assert db.session.get(User, uid).credits == 60 - quote["fal_credits"]

        monkeypatch.setattr("services.educational_video_gen.is_educational_fal_enabled", lambda: False)

        def fake_demo(_scene, output_path, **_kwargs):
            with open(output_path, "wb") as output:
                output.write(b"demo")

        def fake_tts(_text, voice="en-NG-AbeoNeural"):
            fd, path = tempfile.mkstemp(prefix="afrigen-test-tts_", suffix=".mp3")
            os.close(fd)
            with open(path, "wb") as output:
                output.write(b"audio")
            tts_paths.append(path)
            return path

        def fake_render(*, output_segment_path, **_kwargs):
            with open(output_segment_path, "wb") as output:
                output.write(b"segment")

        def fake_master(_segments, output_mp4, **_kwargs):
            with open(output_mp4, "wb") as output:
                output.write(b"validated master")

        tts_paths = []
        monkeypatch.setattr("services.instructional_video._generate_demonstration_scene_video", fake_demo)
        monkeypatch.setattr("services.instructional_video._synthesize_tts_to_mp3", fake_tts)
        monkeypatch.setattr("services.instructional_video.render_broadcast_scene_segment", fake_render)
        monkeypatch.setattr("services.instructional_video.master_broadcast_mp4", fake_master)
        monkeypatch.setattr("services.instructional_video.probe_media_duration", lambda *a, **k: 8.0)

        assert run_pending_instructional_video_jobs() is True
        first_job = db.session.get(EduProductionJob, info["edu_job_id"])
        first_outputs = json.loads(first_job.outputs_json or "{}")
        from services.instructional_video import produce_approved_edu_project
        assert produce_approved_edu_project(info["edu_job_id"])["ok"] is True

        db.session.expire_all()
        job = db.session.get(EduProductionJob, info["edu_job_id"])
        content = db.session.get(UserContent, info["job_id"])
        metadata = json.loads(content.content_metadata or "{}")
        finish_reason = f"Educational Studio finishing fee [job:{job.id}]"
        finish = CreditLedger.query.filter_by(user_id=uid, reason=finish_reason).first()
        assert job.status == "ready"
        assert content.status == "ready"
        saved_outputs = json.loads(job.outputs_json or "{}")
        assert saved_outputs.get("en")
        assert content.file_url == saved_outputs.get("en")
        assert metadata.get("outputs", {}).get("en") == saved_outputs.get("en")
        assert metadata["credit_finishing_charged"] is False
        assert finish is None
        assert CreditLedger.query.filter_by(user_id=uid, reason=finish_reason).count() == 0
        assert metadata["credit_total_charged"] == quote["total_credits"] == 10
        assert db.session.get(User, uid).credits == 60 - quote["total_credits"]

        for output_set in (first_outputs, json.loads(job.outputs_json or "{}")):
            for output_url in output_set.values():
                path = output_url.lstrip("/").replace("/", os.sep)
                if os.path.isfile(path):
                    os.remove(path)
        for path in tts_paths:
            if os.path.isfile(path):
                os.remove(path)


def test_refund_database_failure_keeps_wallet_and_ledger_atomic(monkeypatch):
    with app.app_context():
        director = User(username="atomic_dir", email="atomic@afrigen.com", password="x", plan="director", credits=100)
        db.session.add(director)
        db.session.commit()
        uid = director.id
        project = create_edu_project_from_script(
            user_id=uid, raw_script=FAL_RENDER_SCRIPT, language_mode="en",
            target_duration_minutes=1,
        )
        approve_project_for_production(project, uid)
        quote = estimate_educational_production_cost(build_project_snapshot(project))
        ok, info = submit_approved_project_for_production(
            app, project, uid, idempotency_key="refund-transaction-failure", sync=False,
            approved_credit_cost=quote["total_credits"],
        )
        assert ok is True and quote["fal_credits"] > 0

        monkeypatch.setattr("services.educational_video_gen.is_educational_fal_enabled", lambda: False)
        monkeypatch.setattr(
            "services.instructional_video._generate_demonstration_scene_video",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Simulated render failure")),
        )
        session = db.session()
        refund_write_failed = {"value": False}

        def fail_refund_flush(session_arg, _flush_context, _instances):
            if not refund_write_failed["value"] and any(
                isinstance(item, CreditLedger)
                and item.reason.startswith("Educational Studio refund [job:")
                for item in session_arg.new
            ):
                refund_write_failed["value"] = True
                raise RuntimeError("Simulated database failure inserting refund ledger")

        event.listen(session, "before_flush", fail_refund_flush)
        try:
            assert run_pending_instructional_video_jobs() is False
        finally:
            event.remove(session, "before_flush", fail_refund_flush)

        db.session.expire_all()
        job = db.session.get(EduProductionJob, info["edu_job_id"])
        content = db.session.get(UserContent, info["job_id"])
        metadata = json.loads(content.content_metadata or "{}")
        debit = CreditLedger.query.filter_by(
            user_id=uid,
            reason=f"Educational Studio FAL scenes [refund-transaction-failure]",
        ).first()
        refund = CreditLedger.query.filter_by(
            user_id=uid, reason=f"Educational Studio refund [job:{content.id}]"
        ).first()
        assert debit is not None and debit.delta == -quote["fal_credits"]
        assert refund is None
        assert refund_write_failed["value"] is True
        assert db.session.get(User, uid).credits == 100 - quote["fal_credits"]
        assert job.status == "failed"
        assert content.status == "failed"
        assert job.credit_refunded is False
        assert metadata["credit_refunded"] is False
