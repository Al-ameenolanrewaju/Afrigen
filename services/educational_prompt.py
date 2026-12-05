"""Turn a single learner prompt into the existing Script Studio production format.

This adapter uses the application's configured Groq key when available. It does
not call media or video-generation providers; the existing render queue handles
that after the lesson script has been validated.
"""
from __future__ import annotations

import json
import os
import re

from services.instructional_video import parse_production_script


class EducationalPromptError(ValueError):
    """A prompt could not be converted into a safe production script."""


MAX_PROMPT_LENGTH = 4000
MAX_SCRIPT_LENGTH = 50000
TIMEOUT = (10, 90)


def generate_educational_script(prompt: str, adapter=None) -> dict:
    prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()
    if not prompt:
        raise EducationalPromptError("Paste a topic or learning prompt to continue.")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise EducationalPromptError("Keep your prompt under 4,000 characters.")

    from services.provider_manager import GroqAdapter

    adapter = adapter or GroqAdapter()
    if not adapter.is_enabled:
        raise EducationalPromptError("Educational video generation is temporarily unavailable. Please try again later.")
    model = (os.environ.get("EDUCATIONAL_SCRIPT_MODEL") or os.environ.get("GROQ_MODEL") or "").strip()
    system_prompt = (
        "You are an expert educational instructional designer. Convert the user's "
        "topic into a factual, engaging, self-contained lesson video script. "
        "Return ONLY valid JSON with keys course, lesson, opening_vo, scenes, "
        "conclusion_vo. scenes must be an array of 4 to 7 objects, each with "
        "title, visual_direction, callout, vo_en, and vo_pcm. Provide accurate, "
        "natural Nigerian Pidgin narration in vo_pcm that faithfully conveys the "
        "English meaning without adding facts. Narration must be clear, accurate, "
        "age-appropriate, and explain concepts rather than merely list them. "
        "Visual directions must describe specific, relevant educational imagery, "
        "diagrams, demonstrations or real-world footage. Do not request text inside "
        "generated images. Do not invent statistics, citations, quotations or facts. "
        "If the topic is ambiguous, make a reasonable introductory lesson."
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    try:
        raw = adapter.generate(
            messages,
            model=model or None,
            temperature=0.35,
            max_tokens=6500,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        raise EducationalPromptError("The lesson planner is temporarily unavailable. Please try again.") from exc
    try:
        lesson = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise EducationalPromptError("The lesson could not be prepared. Please try a more specific prompt.") from exc

    scenes = lesson.get("scenes")
    if not isinstance(scenes, list) or not 4 <= len(scenes) <= 7:
        raise EducationalPromptError("The lesson planner returned an incomplete scene plan. Please try again.")

    lines = [
        f"Course: {str(lesson.get('course') or 'Educational Lesson')[:180]}",
        f"Lesson: {str(lesson.get('lesson') or prompt)[:220]}",
        "",
        "OPENING",
        "Narration: " + str(lesson.get("opening_vo") or "")[:1800],
        "",
    ]
    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise EducationalPromptError("The lesson planner returned an invalid scene.")
        title = str(scene.get("title") or f"Lesson section {index}")[:180]
        visual = str(scene.get("visual_direction") or "")[:900]
        callout = str(scene.get("callout") or "")[:260]
        narration = str(scene.get("vo_en") or "")[:2600]
        pidgin_narration = str(scene.get("vo_pcm") or "")[:2600]
        if not visual.strip() or not narration.strip() or not pidgin_narration.strip():
            raise EducationalPromptError("The lesson planner returned a scene without visuals or narration.")
        lines.extend([
            f"SCENE {index} — {title}",
            f"Visual Direction: {visual}",
            f"On-Screen Callout: {callout}",
            f"[Voiceover - English (EN)]: {narration}",
            f"[Voiceover - Nigerian Pidgin (PCM)]: {pidgin_narration}",
            "",
        ])
    lines.extend([
        "CONCLUSION",
        "Narration: " + str(lesson.get("conclusion_vo") or "")[:1800],
    ])
    script = "\n".join(lines)
    if len(script) > MAX_SCRIPT_LENGTH:
        raise EducationalPromptError("The generated lesson is too long to render safely.")

    parsed = parse_production_script(script)
    if len(parsed.get("scenes") or []) != len(scenes):
        raise EducationalPromptError("The generated lesson did not pass production validation.")
    if any(not scene.get("vo_en") or not scene.get("visual_direction") for scene in parsed["scenes"]):
        raise EducationalPromptError("The generated lesson is missing narration or visual direction.")
    return {
        "script": script,
        "course": parsed.get("course"),
        "lesson": parsed.get("lesson"),
        "scenes": len(parsed["scenes"]),
    }
