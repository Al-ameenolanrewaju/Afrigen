"""Tests for the one-prompt Educational Studio lesson planner."""
import json
from unittest.mock import Mock

import pytest

from services.educational_prompt import EducationalPromptError, generate_educational_script


def _lesson_payload():
    return {
        "course": "Basic Science",
        "lesson": "The Water Cycle",
        "opening_vo": "Water moves continuously through Earth's systems.",
        "scenes": [
            {
                "title": f"Stage {index}",
                "visual_direction": f"An accurate educational diagram of water cycle stage {index}.",
                "callout": f"Stage {index}",
                "vo_en": " ".join(f"Explain water cycle stage {index} clearly with accurate examples and details about evaporation condensation precipitation collection energy movement and how each process connects to the next step" for _ in range(12)),
                "vo_pcm": " ".join(f"Make I explain water cycle stage {index} clearly with correct examples and details about evaporation condensation rain collection energy movement and how each process connect to the next step" for _ in range(12)),
            }
            for index in range(1, 5)
        ],
        "conclusion_vo": "The stages form one continuous cycle.",
    }


class FakeGroqAdapter:
    is_enabled = True

    def __init__(self, payload=None):
        self.payload = payload or _lesson_payload()
        self.messages = None

    def generate(self, messages, **kwargs):
        self.messages = messages
        return json.dumps(self.payload)


def test_prompt_planner_returns_parser_compatible_script():
    adapter = FakeGroqAdapter()
    result = generate_educational_script("Explain the water cycle", adapter=adapter)

    assert result["scenes"] == 4
    assert result["lesson"] == "The Water Cycle"
    assert "SCENE 1" in result["script"]
    assert "[Voiceover - English (EN)]:" in result["script"]
    assert "[Voiceover - Nigerian Pidgin (PCM)]:" in result["script"]
    assert adapter.messages[1]["content"] == "Explain the water cycle"


def test_prompt_planner_requires_provider_configuration():
    adapter = Mock()
    adapter.is_enabled = False
    with pytest.raises(EducationalPromptError, match="temporarily unavailable"):
        generate_educational_script("Explain photosynthesis", adapter=adapter)


def test_prompt_planner_rejects_empty_and_oversized_prompts():
    with pytest.raises(EducationalPromptError):
        generate_educational_script("   ", adapter=FakeGroqAdapter())
    with pytest.raises(EducationalPromptError):
        generate_educational_script("x" * 4001, adapter=FakeGroqAdapter())


def test_prompt_planner_rejects_incomplete_scene_plan():
    payload = _lesson_payload()
    payload["scenes"] = payload["scenes"][:2]
    with pytest.raises(EducationalPromptError, match="incomplete scene plan"):
        generate_educational_script("Explain photosynthesis", adapter=FakeGroqAdapter(payload))


class SequenceGroqAdapter(FakeGroqAdapter):
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.messages = None
        self.is_enabled = True

    def generate(self, messages, **kwargs):
        self.messages = messages
        return json.dumps(self.payloads.pop(0))


def test_prompt_planner_retries_a_scene_missing_pidgin_narration():
    incomplete = _lesson_payload()
    incomplete["scenes"][0]["vo_pcm"] = ""
    adapter = SequenceGroqAdapter([incomplete, _lesson_payload()])

    result = generate_educational_script(
        "Explain the water cycle", adapter=adapter, language_mode="both"
    )

    assert result["scenes"] == 4
    assert len(adapter.payloads) == 0


def test_prompt_planner_does_not_require_pidgin_for_english_only():
    payload = _lesson_payload()
    for scene in payload["scenes"]:
        scene["vo_pcm"] = ""

    result = generate_educational_script(
        "Explain the water cycle", adapter=FakeGroqAdapter(payload), language_mode="en"
    )

    assert result["scenes"] == 4



def test_prompt_planner_uses_another_live_model_after_rate_limit():
    class RateLimitedError(Exception):
        status_code = 429

    class DiscoveringAdapter(FakeGroqAdapter):
        def __init__(self):
            super().__init__()
            self.models_tried = []

        def _get_model_candidates(self, preferred=()):
            return ["preferred-live-model", "backup-live-model"]

        def generate(self, messages, **kwargs):
            self.models_tried.append(kwargs.get("model"))
            if kwargs.get("model") == "preferred-live-model":
                raise RateLimitedError("rate limited")
            return json.dumps(self.payload)

    adapter = DiscoveringAdapter()
    result = generate_educational_script(
        "Explain the water cycle", adapter=adapter, language_mode="en"
    )

    assert result["scenes"] == 4
    assert adapter.models_tried == ["preferred-live-model", "backup-live-model"]


def test_prompt_planner_reports_rate_limit_without_charging_credits():
    class RateLimitedError(Exception):
        status_code = 429

    class BusyAdapter(FakeGroqAdapter):
        def _get_model_candidates(self, preferred=()):
            return ["live-model-a", "live-model-b"]

        def generate(self, messages, **kwargs):
            raise RateLimitedError("rate limited")

    with pytest.raises(EducationalPromptError, match="no credits have been charged"):
        generate_educational_script(
            "Explain photosynthesis", adapter=BusyAdapter(), language_mode="en"
        )
