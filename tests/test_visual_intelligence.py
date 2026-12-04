"""Tests for lesson-aware visual planning and safe asset fallback."""
from services.visual_intelligence import (
    build_visual_intelligence_plan,
    resolve_scene_visual,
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
        uploaded_assets={2: {"url": "https://assets.example.test/clip.mp4"}},
        stock_search=lambda *_: [{"url": "https://stock.example.test/clip.mp4", "license": "CC", "source_url": "https://stock.example.test"}],
        allow_paid_generation=True,
        credits_approved=True,
        fal_generate=lambda *_: {"success": True, "url": "https://generated.example.test/clip.mp4"},
    )
    assert result["source"] == "uploaded"


def test_stock_requires_license_and_source_metadata():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(
        plan,
        stock_search=lambda *_: [
            {"url": "https://stock.example.test/unlicensed.mp4"},
            {"url": "https://stock.example.test/licensed.mp4", "license": "Pexels License", "source_url": "https://www.pexels.com/video/example"},
        ],
    )
    assert result["source"] == "approved_stock"
    assert result["asset"]["license"] == "Pexels License"


def test_fal_fallback_is_two_seconds_and_requires_explicit_credit_approval():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    calls = []
    def generate(prompt, duration):
        calls.append((prompt, duration))
        return {"success": True, "url": "https://generated.example.test/action.mp4"}

    denied = resolve_scene_visual(plan, fal_generate=generate, allow_paid_generation=True, credits_approved=False)
    assert denied["status"] == "missing"
    assert calls == []

    approved = resolve_scene_visual(plan, fal_generate=generate, allow_paid_generation=True, credits_approved=True)
    assert approved["source"] == "generated_fallback"
    assert approved["duration_seconds"] == 2
    assert calls[0][1] == 2
    assert "loosen" in calls[0][0].lower()
    assert "hands" in calls[0][0].lower()


def test_missing_visual_is_reported_not_replaced_with_unrelated_filler():
    plan = build_visual_intelligence_plan(_lesson())["scenes"][1]
    result = resolve_scene_visual(plan)
    assert result["status"] == "missing"
    assert result["source"] is None
