import json
from unittest.mock import patch

from services.lesson_prompt_parser import generate_lesson_plan
from services.instructional_video import parse_production_script


def _valid_plan():
    return {
        "course": "Barbering",
        "lesson": "Clipper Anatomy",
        "opening_vo": "Today we will study clipper anatomy.",
        "conclusion_vo": "You can now identify the main components.",
        "scenes": [
            {"title": "Identify clipper parts", "visual_direction": "Close-up labelled view of clipper parts", "vo_en": "Identify the housing and blade.", "vo_pcm": "Make you identify the body and blade.", "source_basis": "clipper anatomy", "callout": "Main components"},
            {"title": "Understand the motor", "visual_direction": "Show an animated motor mechanism moving", "vo_en": "The motor drives blade movement.", "vo_pcm": "Na motor dey move the blade.", "source_basis": "motor operation", "callout": "Motor action"},
            {"title": "Attach a guard", "visual_direction": "Hands attach a guard to the clipper in one continuous shot", "vo_en": "Align the guard and press until it locks.", "vo_pcm": "Line up the guard, press am make e lock.", "source_basis": "guard attachment", "callout": "Guard attachment"},
        ],
    }


def test_plain_lesson_prompt_is_converted_to_scene_schema():
    with patch("services.provider_manager.provider_manager.generate_text", return_value=json.dumps(_valid_plan())) as generate:
        parsed = parse_production_script("Teach clipper anatomy, motor operation and guard attachment.")
    assert len(parsed["scenes"]) == 3
    assert parsed["scenes"][2]["scene_number"] == 3
    assert parsed["scenes"][2]["visual_direction"].startswith("Hands attach")
    assert all(scene["vo_pcm"].strip() for scene in parsed["scenes"])
    assert parsed["source_format"] == "plain_prompt"
    assert generate.call_args.kwargs["task_type"] == "Audio Script"
    assert generate.call_args.kwargs["max_tokens"] == 1200
    assert generate.call_args.kwargs["response_format"] == {"type": "json_object"}


def test_structured_script_does_not_call_ai_planner():
    script = """Course: Barbering
Lesson: Clipper Anatomy
SCENE 1 — Components
Visual Direction: Show clipper components.
[Voiceover - English (EN)]: Identify the parts."""
    with patch("services.provider_manager.provider_manager.generate_text") as generate:
        parsed = parse_production_script(script)
    assert len(parsed["scenes"]) == 1
    generate.assert_not_called()


def test_incomplete_ai_plan_is_rejected():
    with patch("services.provider_manager.provider_manager.generate_text", return_value='{"scenes": []}'):
        try:
            generate_lesson_plan("Teach clipper anatomy.")
        except ValueError as exc:
            assert "complete lesson scene plan" in str(exc)
        else:
            raise AssertionError("Expected incomplete plan to be rejected")



def test_plain_prompt_rejects_missing_pidgin_voiceover():
    plan = _valid_plan()
    plan["scenes"][1]["vo_pcm"] = ""
    with patch("services.provider_manager.provider_manager.generate_text", return_value=json.dumps(plan)):
        try:
            generate_lesson_plan("Teach clipper anatomy.")
        except ValueError as exc:
            assert "English and Nigerian Pidgin" in str(exc)
        else:
            raise AssertionError("Expected missing Pidgin narration to be rejected")



def test_malformed_json_returns_retryable_planner_error():
    with patch("services.provider_manager.provider_manager.generate_text", return_value='{"scenes": [ {"title": "broken" }'):
        try:
            generate_lesson_plan("Teach clipper anatomy.")
        except ValueError as exc:
            assert "incomplete lesson plan" in str(exc)
        else:
            raise AssertionError("Expected malformed JSON to be rejected safely")



def test_scene_plan_rejects_technical_procedure_not_in_source_prompt():
    plan = _valid_plan()
    plan["scenes"][2]["visual_direction"] = (
        "Hands attach the guard, then adjust the blade tension screw with a small tool."
    )
    with patch(
        "services.provider_manager.provider_manager.generate_text",
        return_value=json.dumps(plan),
    ):
        try:
            generate_lesson_plan(
                "Teach clipper anatomy, motor operation and guard attachment."
            )
        except ValueError as exc:
            assert "not in your lesson prompt" in str(exc)
            assert "tension screw" in str(exc)
        else:
            raise AssertionError("Expected unsupported technical procedure to be rejected")


def test_scene_plan_requires_verbatim_source_basis():
    plan = _valid_plan()
    plan["scenes"][0]["source_basis"] = "The clipper has four main components."
    with patch(
        "services.provider_manager.provider_manager.generate_text",
        return_value=json.dumps(plan),
    ):
        try:
            generate_lesson_plan(
                "Teach clipper anatomy, motor operation and guard attachment."
            )
        except ValueError as exc:
            assert "English and Nigerian Pidgin narration grounded" in str(exc)
        else:
            raise AssertionError("Expected a non-source citation to be rejected")


def test_english_only_plan_does_not_require_pidgin_narration():
    plan = _valid_plan()
    for scene in plan["scenes"]:
        scene["vo_pcm"] = ""
    with patch("services.provider_manager.provider_manager.generate_text", return_value=json.dumps(plan)) as generate:
        parsed = generate_lesson_plan("Teach clipper anatomy, motor operation and guard attachment.", language_mode="en")
    assert len(parsed["scenes"]) == 3
    assert all(scene["vo_en"] and not scene["vo_pcm"] for scene in parsed["scenes"])
    assert parsed["language_mode"] == "en"
    system_message = generate.call_args.kwargs["messages"][0]["content"]
    assert "Leave vo_pcm empty" in system_message


def test_pidgin_only_plan_does_not_require_english_narration():
    plan = _valid_plan()
    for scene in plan["scenes"]:
        scene["vo_en"] = ""
    with patch("services.provider_manager.provider_manager.generate_text", return_value=json.dumps(plan)) as generate:
        parsed = generate_lesson_plan("Teach clipper anatomy, motor operation and guard attachment.", language_mode="pidgin")
    assert len(parsed["scenes"]) == 3
    assert all(scene["vo_pcm"] and not scene["vo_en"] for scene in parsed["scenes"])
    assert parsed["language_mode"] == "pcm"
    system_message = generate.call_args.kwargs["messages"][0]["content"]
    assert "Leave vo_en empty" in system_message


def test_source_basis_matching_ignores_whitespace_only_differences():
    plan = _valid_plan()
    plan["scenes"][0]["source_basis"] = "clipper   anatomy"
    with patch("services.provider_manager.provider_manager.generate_text", return_value=json.dumps(plan)):
        parsed = generate_lesson_plan("Teach clipper anatomy, motor operation and guard attachment.")
    assert len(parsed["scenes"]) == 3
