from unittest.mock import patch

from app import app
from routes.main import _usable_refinement, refine_prompt_free
from services.claude import _refinement_is_usable, refine_prompt


def test_refinement_rejects_clarification_instead_of_prompt():
    response = (
        "I’m sorry, but I need more details about what you’d like to animate. "
        "Could you please describe the subject, setting, and mood?"
    )

    assert not _refinement_is_usable("Animate this", response)
    assert _usable_refinement("Animate this", response) == "Animate this"


def test_video_refinement_falls_back_to_usable_prompt():
    response = (
        "I’m sorry, but I need more details about what you’d like to animate. "
        "Could you please describe the subject, setting, and mood?"
    )

    with patch(
        "services.claude.provider_manager.generate_text",
        return_value=response,
    ):
        refined = refine_prompt("Animate this", style="cinematic")

    assert refined == "Animate this"



def test_voiceover_text_does_not_block_visual_prompt_refinement():
    original = (
        "A golden retriever in a blue raincoat runs through a quiet park in London "
        "during heavy rain and jumps over a puddle. Autumn leaves cover the wet pathway. "
        'Voiceover: "Even on the rainiest days, every little adventure is worth the journey." '
        "Create a detailed cinematic video with one clear main subject and action."
    )
    refined = (
        "A golden retriever in a blue raincoat runs through a quiet park in London "
        "during heavy rain and jumps over a puddle. Autumn leaves cover the wet pathway. "
        "A smooth low-angle tracking shot follows the dog with realistic natural lighting "
        "and a warm cinematic mood."
    )

    assert _refinement_is_usable(original, refined)


def test_failed_video_refinement_returns_original_without_generic_boilerplate():
    original = "A golden retriever running through a rainy London park."

    with patch(
        "services.claude.provider_manager.generate_text",
        side_effect=RuntimeError("provider unavailable"),
    ):
        refined = refine_prompt(original, style="cinematic")

    assert refined == original
    assert "Create a detailed" not in refined

def test_free_prompt_refinement_returns_homepage_response_key_and_style():
    with app.test_request_context(
        "/refine-prompt",
        method="POST",
        json={"prompt": "A woman walking through Lagos", "style": "realistic"},
    ):
        with patch("routes.main.refine_prompt", return_value="A refined video prompt.") as refine:
            response = refine_prompt_free()

    assert response.get_json()["refined_prompt"] == "A refined video prompt."
    assert response.get_json()["refined"] == "A refined video prompt."
    refine.assert_called_once()
    assert refine.call_args.args == ("A woman walking through Lagos", "realistic")


def test_refinement_rejects_subject_substitution_even_with_shared_words():
    from services.claude import _preserves_prompt_intent

    original = "A red apple on a white table"
    substituted = "A beautiful portrait of a woman beside a red background"

    assert not _preserves_prompt_intent(original, substituted)
    assert not _refinement_is_usable(original, substituted)


def test_refinement_accepts_enriched_prompt_that_preserves_all_key_details():
    from services.claude import _preserves_prompt_intent

    original = "A red apple on a white table"
    refined = (
        "A red apple rests on a white table, photographed in soft natural "
        "window light with a clean composition and crisp detail."
    )

    assert _preserves_prompt_intent(original, refined)
    assert _refinement_is_usable(original, refined)


def test_image_prompt_fallback_does_not_invent_african_portrait():
    with patch(
        "services.claude.provider_manager.generate_text",
        side_effect=RuntimeError("provider unavailable"),
    ):
        refined = __import__(
            "services.claude", fromlist=["refine_image_prompt"]
        ).refine_image_prompt("A red apple on a white table", style="realistic")

    assert "red apple on a white table" in refined
    assert "African woman" not in refined
    assert "African environment" not in refined


def test_refinement_preserves_requested_quantities():
    from services.claude import _preserves_prompt_intent

    assert _preserves_prompt_intent(
        "Three red apples on a table",
        "Three red apples are arranged neatly on a wooden table in soft light.",
    )
    assert not _preserves_prompt_intent(
        "Three red apples on a table",
        "Two red apples are arranged neatly on a wooden table in soft light.",
    )
