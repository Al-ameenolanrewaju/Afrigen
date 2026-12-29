from services.audio import extract_explicit_voiceover_text, generate_video_script
from services.provider_manager import provider_manager


def test_video_script_uses_refined_visual_direction_and_scene_order(monkeypatch):
    captured = {}

    def fake_generate_text(**kwargs):
        captured.update(kwargs)
        return "First, the red train enters the station. Then, passengers step aboard."

    monkeypatch.setattr(provider_manager, "generate_text", fake_generate_text)

    result = generate_video_script(
        "Show a train arriving in Lagos.",
        visual_prompt=(
            "Wide establishing shot of a red commuter train approaching a Lagos station; "
            "cut to the doors opening; passengers then board."
        ),
    )

    assert result == "First, the red train enters the station. Then, passengers step aboard."
    assert captured["task_type"] == "Audio Script"
    messages = captured["messages"]
    system_prompt = messages[0]["content"].lower()
    user_prompt = messages[1]["content"].lower()
    assert "same order" in system_prompt
    assert "never narrate an action before it appears" in system_prompt
    assert "red commuter train approaching a lagos station" in user_prompt
    assert "doors opening" in user_prompt
    assert "passengers then board" in user_prompt
    assert "show a train arriving in lagos" in user_prompt


def test_video_script_handles_missing_visual_prompt(monkeypatch):
    captured = {}

    def fake_generate_text(**kwargs):
        captured.update(kwargs)
        return "A quiet sunrise spreads across the city."

    monkeypatch.setattr(provider_manager, "generate_text", fake_generate_text)

    result = generate_video_script("A quiet sunrise over the city.")

    assert result == "A quiet sunrise spreads across the city."
    assert "A quiet sunrise over the city." in captured["messages"][1]["content"]


def test_explicit_voiceover_text_is_preserved_exactly():
    prompt = 'A dog runs in a park. Nigerian English voiceover: "Even on the rainiest days, every little adventure is worth the journey."'
    assert extract_explicit_voiceover_text(prompt) == (
        "Even on the rainiest days, every little adventure is worth the journey."
    )


def test_explicit_voiceover_supports_single_quotes_and_narration_label():
    prompt = "Narration: 'Hello there, welcome to Afrigen!'"
    assert extract_explicit_voiceover_text(prompt) == "Hello there, welcome to Afrigen!"


def test_missing_explicit_voiceover_returns_none():
    assert extract_explicit_voiceover_text("A dog runs through a park in the rain.") is None
