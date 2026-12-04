"""Tests for lesson-aware visual planning and safe asset fallback."""
from services.visual_intelligence import (
    build_visual_intelligence_plan,
    resolve_scene_visual,
    pixabay_stock_video_search,
    validate_paid_scene_approval,
)


def _lesson():
    return {
        "course": "Barbing & Modern Grooming",
        "lesson": "Clipper Anatomy and Guard Calibration",
        "scenes": [
            {
                "scene_number": 1,
                "title": "Electromagnetic motor comparison",
                "visual_direction": "Explain the internal motor mechanism and compare rotary drive.",
                "vo_en": "The electromagnetic motor moves the blade rapidly.",
            },
            {
                "scene_number": 2,
                "title": "Blade setback calibration",
                "visual_direction": "Loosen both screws, align the moving blade, then tighten alternately.",
                "vo_en": "Test the blade alignment before use.",
            },
        ],
    }


def test_planner_identifies_practical_actions_and_mechanism_visuals():
    plan = build_visual_intelligence_plan(_lesson())
    assert plan["requires_practical_visuals"] is True
    assert plan["scenes"][0]["visual_type"] == "mechanism_animation"
    assert plan["scenes"][1]["visual_type"] == "practical_demonstration"
    assert {"loosen", "align", "tighten"}.issubset(set(plan["scenes"][1]["required_actions"]))
    assert plan["scenes"][1]["fallback_duration_seconds"] == 2
    assert plan["scenes"][1]["source_priority"] == ["uploaded", "approved_stock", "generated_fallback"]


def test_uploaded_footage_has_highest_priority():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(
        plan,
        uploaded_assets={2: {"url": "https://assets.example.test/clip.mp4", "kind": "video"}},
        stock_search=lambda *_: [{"url": "https://stock.example.test/clip.mp4", "license": "CC", "source_url": "https://stock.example.test", "suitable": True}],
        allow_paid_generation=True,
        credits_approved=True,
        fal_generate=lambda *_: {"success": True, "url": "https://generated.example.test/clip.mp4"},
    )
    assert result["source"] == "uploaded"


def test_still_upload_cannot_satisfy_practical_motion_scene():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(
        plan,
        uploaded_assets={2: {"url": "https://assets.example.test/diagram.jpg", "kind": "image"}},
    )
    assert result["status"] == "missing"


def test_stock_requires_license_source_and_positive_suitability():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(
        plan,
        stock_search=lambda *_: [
            {"url": "https://stock.example.test/unlicensed.mp4"},
            {"url": "https://stock.example.test/unverified.mp4", "license": "Pixabay Content License", "source_url": "https://pixabay.com/videos/example"},
            {"url": "https://stock.example.test/licensed.mp4", "license": "Pixabay Content License", "source_url": "https://pixabay.com/videos/example", "suitable": True},
        ],
    )
    assert result["source"] == "approved_stock"
    assert result["asset"]["license"] == "Pixabay Content License"


def test_pixabay_search_requires_key_and_caches_results(monkeypatch):
    import services.visual_intelligence as vi

    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    assert pixabay_stock_video_search("barber clipper blade", plan) == []
    monkeypatch.setenv("PIXABAY_API_KEY", "test-key")
    calls = []

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"hits": [{
                "id": 123,
                "pageURL": "https://pixabay.com/videos/barber-clipper-123/",
                "tags": "barber clipper blade loosen screws align tighten calibration test",
                "duration": 12,
                "user": "creator",
                "videos": {"large": {
                    "url": "https://cdn.pixabay.com/video/action.mp4",
                    "width": 1920, "height": 1080,
                }},
            }]}

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr(vi.requests, "get", fake_get)
    cache = {}
    first = pixabay_stock_video_search("barber clipper blade", plan, cache=cache, now=1000)
    second = pixabay_stock_video_search("barber clipper blade", plan, cache=cache, now=1001)
    assert len(calls) == 1
    assert first == second
    assert first[0]["license"] == "Pixabay Content License"
    assert first[0]["suitable"] is True
    assert first[0]["source_url"].startswith("https://pixabay.com/")


def test_pixabay_rejects_stock_matching_only_one_of_multiple_actions(monkeypatch):
    import services.visual_intelligence as vi
    monkeypatch.setenv("PIXABAY_API_KEY", "test-key")

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"hits": [{
                "id": 789,
                "pageURL": "https://pixabay.com/videos/clipper-789/",
                "tags": "barber clipper blade loosen screws",
                "duration": 8,
                "videos": {"medium": {
                    "url": "https://cdn.pixabay.com/video/partial.mp4",
                    "width": 1280, "height": 720,
                }},
            }]}

    monkeypatch.setattr(vi.requests, "get", lambda *a, **k: Response())
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = pixabay_stock_video_search("barber clipper blade", plan, cache={}, now=1000)
    assert result and result[0]["suitable"] is False


def test_pixabay_stock_rejects_unmatched_action_tags(monkeypatch):
    import services.visual_intelligence as vi
    monkeypatch.setenv("PIXABAY_API_KEY", "test-key")

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"hits": [{
                "id": 456,
                "pageURL": "https://pixabay.com/videos/generic-haircut-456/",
                "tags": "haircut barber salon",
                "duration": 8,
                "videos": {"medium": {
                    "url": "https://cdn.pixabay.com/video/generic.mp4",
                    "width": 1280, "height": 720,
                }},
            }]}

    monkeypatch.setattr(vi.requests, "get", lambda *a, **k: Response())
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = pixabay_stock_video_search("barber clipper blade", plan, cache={}, now=1000)
    assert result and result[0]["suitable"] is False


def test_paid_fallback_requires_job_scene_model_and_cost_bound_approval():
    import time
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    calls = []

    def generate(prompt, duration):
        calls.append((prompt, duration))
        return {"success": True, "video_url": "https://generated.example.test/action.mp4"}

    approval = {
        "status": "approved", "approval_id": "approval-123", "approved_by": 7,
        "consumed": False, "job_id": 42, "user_id": 9, "scene_number": 2,
        "provider_model": "fal-ai/kling-video/v1/standard/text-to-video",
        "duration_seconds": 5, "max_provider_cost_usd": 0.30,
        "expires_at": time.time() + 600,
    }
    kwargs = {
        "allow_paid_generation": True, "credits_approved": True,
        "paid_approval": approval, "job_id": 42, "user_id": 9,
        "provider_model": approval["provider_model"], "estimated_cost_usd": 0.225,
        "fal_generate": generate,
    }
    denied = resolve_scene_visual(plan, **{**kwargs, "paid_approval": None})
    assert denied["status"] == "missing"
    assert calls == []
    approved = resolve_scene_visual(plan, **kwargs)
    assert approved["source"] == "generated_fallback"
    assert approved["provider_duration_seconds"] == 5
    assert approved["duration_seconds"] == 2
    assert approved["trim_to_seconds"] == 2
    assert calls[0][1] == 5
    assert "loosen" in calls[0][0].lower()
    assert "hands" in calls[0][0].lower()
    assert not validate_paid_scene_approval(
        approval, job_id=43, user_id=9, scene_number=2,
        provider_model=approval["provider_model"], duration_seconds=5,
        estimated_cost_usd=0.225, now=1000,
    )
    assert not validate_paid_scene_approval(
        approval, job_id=42, user_id=9, scene_number=2,
        provider_model=approval["provider_model"], duration_seconds=5,
        estimated_cost_usd=0.31, now=1000,
    )
    assert not validate_paid_scene_approval(
        {**approval, "consumed": True}, job_id=42, user_id=9, scene_number=2,
        provider_model=approval["provider_model"], duration_seconds=5,
        estimated_cost_usd=0.225, now=1000,
    )
    assert not validate_paid_scene_approval(
        {**approval, "expires_at": 999}, job_id=42, user_id=9, scene_number=2,
        provider_model=approval["provider_model"], duration_seconds=5,
        estimated_cost_usd=0.225, now=1000,
    )


def test_missing_visual_is_reported_not_replaced_with_unrelated_filler():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(plan)
    assert result["status"] == "missing"
    assert result["source"] is None


def test_camera_rotation_is_not_a_required_practical_action():
    parsed = {
        "course": "Barbing", "lesson": "Clipper Anatomy",
        "scenes": [{
            "scene_number": 1, "title": "Clipper Anatomy",
            "visual_direction": "Close-up rotating shot of a hair clipper with labelled callouts.",
            "vo_en": "Identify the main components of a hair clipper.",
        }],
    }
    scene = build_visual_intelligence_plan(parsed)["scenes"][0]
    assert scene["required_actions"] == []
    assert scene["requires_motion"] is False


def test_physical_rotation_remains_a_practical_action():
    parsed = {"scenes": [{
        "scene_number": 1, "title": "Blade adjustment",
        "visual_direction": "Rotate the blade assembly by hand to align it.",
        "vo_en": "Show the learner how to rotate the blade assembly.",
    }]}
    scene = build_visual_intelligence_plan(parsed)["scenes"][0]
    assert "rotate" in scene["required_actions"]
    assert scene["requires_motion"] is True
