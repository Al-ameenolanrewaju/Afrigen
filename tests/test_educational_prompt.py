"""Tests for the one-prompt Educational Studio lesson planner."""
import json
from unittest.mock import Mock

import pytest

from services.educational_prompt import (
    EducationalPromptError,
    generate_educational_script,
)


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
                "vo_en": f"Explain water cycle stage {index} clearly and accurately.",
            }
            for index in range(1, 5)
        ],
        "conclusion_vo": "The stages form one continuous cycle.",
    }


def test_prompt_planner_returns_parser_compatible_script(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    session = Mock()
    response = Mock()
    response.json.return_value = {
        "choices": [{"message": {"content": json.dumps(_lesson_payload())}}]
    }
    session.post.return_value = response

    result = generate_educational_script("Explain the water cycle", session=session)

    assert result["scenes"] == 4
    assert result["lesson"] == "The Water Cycle"
    assert "SCENE 1" in result["script"]
    assert "[Voiceover - English (EN)]:" in result["script"]
    response.raise_for_status.assert_called_once()


def test_prompt_planner_requires_api_configuration(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(EducationalPromptError, match="temporarily unavailable"):
        generate_educational_script("Explain photosynthesis")


def test_prompt_planner_rejects_empty_and_oversized_prompts(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    with pytest.raises(EducationalPromptError):
        generate_educational_script("   ")
    with pytest.raises(EducationalPromptError):
        generate_educational_script("x" * 4001)


def test_prompt_planner_rejects_incomplete_scene_plan(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    session = Mock()
    response = Mock()
    payload = _lesson_payload()
    payload["scenes"] = payload["scenes"][:2]
    response.json.return_value = {
        "choices": [{"message": {"content": json.dumps(payload)}}]
    }
    session.post.return_value = response

    with pytest.raises(EducationalPromptError, match="incomplete scene plan"):
        generate_educational_script("Explain photosynthesis", session=session)
