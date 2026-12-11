"""Functional, credit, autosave, version history, and security tests for Hybrid Educational Editor."""
import io
import json
from unittest.mock import patch

from PIL import Image

from app import app
from models import (
    CreditLedger,
    EduProductionJob,
    EduProject,
    EduProjectVersion,
    EduScene,
    EduSceneAsset,
    User,
    UserContent,
    db,
)
from services.educational_prompt import EducationalPromptError


SAMPLE_SCRIPT = """Course: Renewable Energy
Lesson: Solar Microgrids Basics

OPENING
Narration: "Welcome to Solar Microgrids Basics."

SCENE 1 — Photovoltaic Panels
Visual Direction: Solar panels converting sunlight to DC electricity.
On-Screen Callout: PV Effect: Sunlight -> DC Power
[Voiceover - English (EN)]: "Solar panels capture sunlight and generate direct current electricity."
[Voiceover - Nigerian Pidgin (PCM)]: "Solar panel dey catch sun light to make DC electric current."

SCENE 2 — Charge Controller & Battery
Visual Direction: MPPT charge controller feeding a 24V lithium battery bank.
On-Screen Callout: MPPT Regulation + 24V Storage
[Voiceover - English (EN)]: "The charge controller protects the battery bank from overcharging."
[Voiceover - Nigerian Pidgin (PCM)]: "Charge controller dey protect battery make e no spoil."

CONCLUSION
Narration: "Now you understand the core solar microgrid chain."
"""


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def _create_director(username="edu_dir", email="edudir@afrigen.com", credits=100):
    user = User(username=username, email=email, password="x", plan="director", credits=credits)
    db.session.add(user)
    db.session.commit()
    return user.id


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True


def _create_project_via_api(client, user_id):
    _login(client, user_id)
    fake_lesson = {
        "script": SAMPLE_SCRIPT,
        "course": "Renewable Energy",
        "lesson": "Solar Microgrids Basics",
        "scenes": 2,
        "target_duration_minutes": 2,
    }
    with patch("services.educational_prompt.generate_educational_script", return_value=fake_lesson):
        resp = client.post(
            "/movie-studio/script-studio/generate",
            json={
                "prompt": "Explain solar microgrids for beginners",
                "language_mode": "both",
                "visual_mode": "hybrid",
                "voice_id": "en-NG-AbeoNeural",
                "target_duration_minutes": 2,
            },
        )
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["ok"] is True
    assert f"/movie-studio/educational-editor/{data['project_id']}" == data["redirect_url"]
    return data["project_id"]


def test_prompt_prepares_storyboard_without_charging_credits_or_rendering():
    with app.app_context():
        uid = _create_director(credits=50)

    client = app.test_client()
    project_id = _create_project_via_api(client, uid)

    with app.app_context():
        user = db.session.get(User, uid)
        assert user.credits == 50  # Zero credits deducted on storyboard creation!
        assert UserContent.query.filter_by(source="script_studio").count() == 0  # No render queued!
        proj = db.session.get(EduProject, project_id)
        assert proj.status == "storyboard_ready"
        assert len(proj.scenes) == 4  # opening + 2 scenes + conclusion
        assert len(proj.versions) == 1
        assert proj.versions[0].version_number == 1


def test_editor_requires_director_tier_and_owner_authorization():
    with app.app_context():
        owner_id = _create_director("owner1", "owner1@afrigen.com", credits=40)
        other_id = _create_director("other1", "other1@afrigen.com", credits=40)
        free_user = User(username="free1", email="free1@afrigen.com", password="x", plan="free", credits=10)
        db.session.add(free_user)
        db.session.commit()
        free_id = free_user.id

    client = app.test_client()
    project_id = _create_project_via_api(client, owner_id)

    _login(client, free_id)
    assert client.get(f"/movie-studio/educational-editor/{project_id}/state").status_code == 403

    _login(client, other_id)
    assert client.get(f"/movie-studio/educational-editor/{project_id}/state").status_code == 404


def test_scene_crud_reorder_duplicate_delete_and_zero_credit_edits():
    with app.app_context():
        uid = _create_director(credits=45)

    client = app.test_client()
    project_id = _create_project_via_api(client, uid)

    # Get initial state
    state_resp = client.get(f"/movie-studio/educational-editor/{project_id}/state")
    assert state_resp.status_code == 200
    state = state_resp.get_json()
    scenes = state["scenes"]
    orig_count = len(scenes)
    s2 = scenes[1]

    # Edit scene title, narration, subtitles, duration, transition
    s2["title"] = "Solar Panel Physics Edited"
    s2["vo_en"] = "Edited English narration explaining photons and electrons."
    s2["duration_seconds"] = 14.5
    s2["transition_type"] = "fade"
    s2["subtitles"] = [{"id": "c1", "lang": "en", "start": 0.2, "end": 5.5, "text": "Photons knock electrons free."}]

    save_resp = client.post(
        f"/movie-studio/educational-editor/{project_id}/save",
        json={"save_type": "manual", "client_revision": state["project"]["revision"], "scenes": scenes},
    )
    assert save_resp.status_code == 200
    saved = save_resp.get_json()
    assert saved["scenes"][1]["title"] == "Solar Panel Physics Edited"
    assert saved["scenes"][1]["duration_seconds"] == 14.5
    assert saved["scenes"][1]["subtitles"][0]["text"] == "Photons knock electrons free."

    # Add scene
    add_resp = client.post(
        f"/movie-studio/educational-editor/{project_id}/scenes",
        json={"title": "Inverter Sizing", "vo_en": "Size your inverter safely.", "duration_seconds": 9},
    )
    assert add_resp.status_code == 201
    added_state = add_resp.get_json()
    assert len(added_state["scenes"]) == orig_count + 1
    new_scene_id = added_state["scenes"][-1]["id"]

    # Duplicate scene
    dup_resp = client.post(f"/movie-studio/educational-editor/{project_id}/scenes/{new_scene_id}/duplicate")
    assert dup_resp.status_code == 201
    dup_state = dup_resp.get_json()
    assert len(dup_state["scenes"]) == orig_count + 2

    # Rearrange scenes (reverse last two)
    ids = [s["id"] for s in dup_state["scenes"]]
    ids[-1], ids[-2] = ids[-2], ids[-1]
    re_resp = client.post(f"/movie-studio/educational-editor/{project_id}/scenes/reorder", json={"scene_ids": ids})
    assert re_resp.status_code == 200
    assert [s["id"] for s in re_resp.get_json()["scenes"]] == ids

    # Delete duplicated scene
    del_resp = client.delete(f"/movie-studio/educational-editor/{project_id}/scenes/{ids[-1]}")
    assert del_resp.status_code == 200
    assert len(del_resp.get_json()["scenes"]) == orig_count + 1

    # Verify zero credits spent on all these edits
    with app.app_context():
        assert db.session.get(User, uid).credits == 45


def test_autosave_stale_revision_protection_and_version_restore():
    with app.app_context():
        uid = _create_director(credits=50)

    client = app.test_client()
    project_id = _create_project_via_api(client, uid)
    s1 = client.get(f"/movie-studio/educational-editor/{project_id}/state").get_json()
    rev1 = s1["project"]["revision"]

    # Manual save -> advances revision to rev1 + 1 and creates version 2
    s1["scenes"][0]["title"] = "Updated v2 Title"
    r_ok = client.post(
        f"/movie-studio/educational-editor/{project_id}/save",
        json={"save_type": "manual", "client_revision": rev1, "scenes": s1["scenes"]},
    )
    assert r_ok.status_code == 200
    s2 = r_ok.get_json()
    assert s2["project"]["revision"] > rev1
    assert s2["version_created"] == 2

    # Stale autosave with old rev1 must return 409 and NOT overwrite v2
    s1["scenes"][0]["title"] = "Stale Overwrite Attempt"
    r_stale = client.post(
        f"/movie-studio/educational-editor/{project_id}/save",
        json={"save_type": "autosave", "client_revision": rev1, "scenes": s1["scenes"]},
    )
    assert r_stale.status_code == 409
    assert r_stale.get_json()["stale_revision"] is True
    assert r_stale.get_json()["current_state"]["scenes"][0]["title"] == "Updated v2 Title"

    # Restore version 1 -> restores original title AND creates NEW version 3 (history preserved)
    v1_id = next(v["id"] for v in s2["versions"] if v["version_number"] == 1)
    r_restore = client.post(f"/movie-studio/educational-editor/{project_id}/versions/{v1_id}/restore")
    assert r_restore.status_code == 200
    restored = r_restore.get_json()
    assert restored["scenes"][0]["title"] == "Lesson Introduction"
    assert restored["project"]["current_version_number"] == 3
    assert len(restored["versions"]) == 3


def test_media_upload_stock_select_voiceover_and_confirmed_ai_replacement(monkeypatch):
    with app.app_context():
        uid = _create_director(credits=25)

    client = app.test_client()
    project_id = _create_project_via_api(client, uid)
    state = client.get(f"/movie-studio/educational-editor/{project_id}/state").get_json()
    scene_id = state["scenes"][1]["id"]

    # 1. Upload valid PNG image (0 credits)
    img_buf = io.BytesIO()
    Image.new("RGB", (640, 360), (20, 90, 140)).save(img_buf, format="PNG")
    img_buf.seek(0)
    up_resp = client.post(
        f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/media/upload",
        data={"file": (img_buf, "solar_diagram.png"), "target": "main"},
        content_type="multipart/form-data",
    )
    assert up_resp.status_code == 200
    up_data = up_resp.get_json()
    assert up_data["asset"]["asset_kind"] == "image"
    assert up_data["asset"]["source_type"] == "uploaded"

    # 2. Select free stock video (0 credits)
    sel_resp = client.post(
        f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/media/select",
        json={
            "url": "https://upload.wikimedia.org/wikipedia/commons/test_solar.mp4",
            "asset_kind": "video",
            "source_type": "stock_search",
            "title": "Solar PV Field",
        },
    )
    assert sel_resp.status_code == 200
    assert sel_resp.get_json()["scenes"][1]["active_asset"]["source_type"] == "stock_search"

    # 3. Individual scene voiceover regeneration (0 credits)
    with patch("services.edu_editor._synthesize_tts_to_mp3") as mock_tts, \
         patch("services.edu_editor.probe_media_duration", return_value=7.2):
        import tempfile
        fd, tmp_mp3 = tempfile.mkstemp(suffix=".mp3")
        import os
        os.close(fd)
        with open(tmp_mp3, "wb") as f:
            f.write(b"ID3mockmp3data" * 100)
        mock_tts.return_value = tmp_mp3

        vo_resp = client.post(
            f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/voiceover",
            json={"lang": "en", "voice_id": "en-NG-EzinneNeural"},
        )
    assert vo_resp.status_code == 200
    assert vo_resp.get_json()["duration"] == 7.2
    assert vo_resp.get_json()["state"]["scenes"][1]["voice_id"] == "en-NG-EzinneNeural"

    with app.app_context():
        assert db.session.get(User, uid).credits == 25  # Still 25 credits!

    # 4. Paid AI image generation requires confirmation first
    unconfirmed = client.post(
        f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/media/generate",
        json={"kind": "ai_image", "prompt": "Solar array in Abuja", "confirm_credit_cost": False},
    )
    assert unconfirmed.status_code == 200
    assert unconfirmed.get_json()["confirmation_required"] is True
    assert unconfirmed.get_json()["credit_cost"] == 2

    # Confirmed paid AI image generation deducts 2 credits once (idempotent!)
    with patch("services.cloudflare_ai.generate_cloudflare_image", return_value={
        "success": True, "image_url": "https://proj.supabase.co/storage/v1/object/public/generated-media/ai.jpg"
    }):
        confirmed = client.post(
            f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/media/generate",
            json={
                "kind": "ai_image",
                "prompt": "Solar array in Abuja",
                "confirm_credit_cost": True,
                "idempotency_key": "ai-img-idem-1",
            },
        )
        dup_confirmed = client.post(
            f"/movie-studio/educational-editor/{project_id}/scenes/{scene_id}/media/generate",
            json={
                "kind": "ai_image",
                "prompt": "Solar array in Abuja",
                "confirm_credit_cost": True,
                "idempotency_key": "ai-img-idem-1",
            },
        )
    assert confirmed.status_code == 200
    assert dup_confirmed.status_code == 200
    assert dup_confirmed.get_json()["duplicate"] is True
    with app.app_context():
        assert db.session.get(User, uid).credits == 23  # Deducted 2 once!


def test_approval_invalidation_and_idempotent_production_submission():
    with app.app_context():
        uid = _create_director(credits=30)

    client = app.test_client()
    project_id = _create_project_via_api(client, uid)

    # Cannot produce before approval
    pre_prod = client.post(
        f"/movie-studio/educational-editor/{project_id}/produce",
        json={"idempotency_key": "prod-key-1"},
    )
    assert pre_prod.status_code == 409

    # Approve project
    app_resp = client.post(f"/movie-studio/educational-editor/{project_id}/approve")
    assert app_resp.status_code == 200
    approved_state = app_resp.get_json()
    assert approved_state["project"]["status"] == "approved"

    # Editing after approval invalidates approval!
    approved_state["scenes"][0]["title"] = "Changed After Approval"
    edit_resp = client.post(
        f"/movie-studio/educational-editor/{project_id}/save",
        json={"save_type": "autosave", "client_revision": approved_state["project"]["revision"], "scenes": approved_state["scenes"]},
    )
    assert edit_resp.status_code == 200
    assert edit_resp.get_json()["project"]["status"] == "draft"

    # Must re-approve
    assert client.post(f"/movie-studio/educational-editor/{project_id}/produce", json={"idempotency_key": "prod-key-2"}).status_code == 409
    assert client.post(f"/movie-studio/educational-editor/{project_id}/approve").status_code == 200

    # Confirm the exact current quote before production. The server rejects missing or stale approval.
    quote = client.get(f"/movie-studio/educational-editor/{project_id}/state").get_json()
    approved_cost = quote["production_cost_estimate"]["total_credits"]
    fal_scene_cost = quote["production_cost_estimate"]["fal_credits"]

    # Produce twice with the same approval -> only 1 job and 1 deduction.
    r1 = client.post(f"/movie-studio/educational-editor/{project_id}/produce", json={"idempotency_key": "prod-key-final", "approved_credit_cost": approved_cost})
    r2 = client.post(f"/movie-studio/educational-editor/{project_id}/produce", json={"idempotency_key": "prod-key-final", "approved_credit_cost": approved_cost})
    # Double-click with a different key while active on the same version remains idempotent.
    r3 = client.post(f"/movie-studio/educational-editor/{project_id}/produce", json={"idempotency_key": "prod-key-double-click", "approved_credit_cost": approved_cost})

    assert r1.status_code == 202
    assert r2.status_code == 200 and r2.get_json()["duplicate"] is True
    assert r3.status_code == 200 and r3.get_json()["duplicate"] is True

    with app.app_context():
        assert db.session.get(User, uid).credits == 30 - fal_scene_cost  # FAL portion charged once; finishing fee deferred.
        assert EduProductionJob.query.filter_by(project_id=project_id).count() == 1
        assert UserContent.query.filter_by(source="script_studio", user_id=uid).count() == 1
