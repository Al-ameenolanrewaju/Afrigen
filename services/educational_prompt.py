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


def generate_educational_script(prompt: str, adapter=None, language_mode: str = "both", target_duration_minutes: int = 3) -> dict:
    prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()
    if not prompt:
        raise EducationalPromptError("Paste a topic or learning prompt to continue.")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise EducationalPromptError("Keep your prompt under 4,000 characters.")

    allowed_durations = {1, 2, 3, 5, 10}
    try:
        target_duration_minutes = int(target_duration_minutes)
    except (TypeError, ValueError):
        target_duration_minutes = 3
    if target_duration_minutes not in allowed_durations:
        raise EducationalPromptError("Choose a video duration between 1 and 10 minutes.")

    target_words = target_duration_minutes * 220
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
        "If the topic is ambiguous, make a reasonable introductory lesson. "
        f"TARGET VIDEO LENGTH: {target_duration_minutes} minute(s). Write enough spoken "
        f"narration across opening_vo, every scene vo_en/vo_pcm, and conclusion_vo "
        f"for approximately {target_words} English words total (about 220 spoken words "
        "per selected minute, giving the narration enough substance to reach the requested runtime at a natural teaching pace). "
        "The finished video may run about 20–40 seconds longer than the selected duration when the explanation needs it. Do not pad with silence or repeat "
        "sentences. Distribute narration evenly across scenes."
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    lesson = None
    last_error = None
    # Never pin the lesson planner to a retired model name. Ask the adapter
    # for models currently available to this API key; fake/test adapters that
    # do not expose discovery retain the normal single-call interface.
    if hasattr(adapter, "_get_model_candidates"):
        model_candidates = adapter._get_model_candidates(preferred=(model,) if model else ())
    else:
        model_candidates = [model or None]

    # Models occasionally omit one required scene field. Repair once before
    # validation so a recoverable formatting omission never becomes a user error.
    for attempt in range(2):
        raw = None
        rate_limit_error = None
        model_errors = []
        for candidate_model in model_candidates:
            try:
                raw = adapter.generate(
                    messages,
                    model=candidate_model,
                    temperature=0.25 if attempt else 0.35,
                    max_tokens=6500,
                    response_format={"type": "json_object"},
                )
                break
            except Exception as exc:
                response = getattr(exc, "response", None)
                status_code = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
                error_code = getattr(exc, "code", None)
                if status_code == 429:
                    rate_limit_error = exc
                    continue
                if status_code == 404 or error_code == "model_not_found":
                    model_errors.append(exc)
                    continue
                raise
        if raw is None:
            if rate_limit_error is not None:
                raise EducationalPromptError(
                    "The lesson planner is busy right now. Please wait a minute and try again; no credits have been charged."
                ) from rate_limit_error
            if model_errors:
                raise EducationalPromptError(
                    "The lesson planner is temporarily unavailable because no discovered model could be used. Please try again later; no credits have been charged."
                ) from model_errors[-1]
            raise EducationalPromptError("The lesson planner is temporarily unavailable. Please try again; no credits have been charged.")
        try:
            candidate = json.loads(raw)
            scenes_candidate = candidate.get("scenes") if isinstance(candidate, dict) else None
            complete = isinstance(scenes_candidate, list) and 4 <= len(scenes_candidate) <= 7
            if complete:
                for item in scenes_candidate:
                    if not isinstance(item, dict) or not str(item.get("visual_direction") or "").strip() or not str(item.get("vo_en") or "").strip():
                        complete = False
                        break
                    if language_mode in {"both", "pcm"} and not str(item.get("vo_pcm") or "").strip():
                        complete = False
                        break
            if complete:
                def spoken_word_count(value):
                    return len(re.findall(r"\b[\w’'-]+\b", str(value or "")))

                english_parts = [candidate.get("opening_vo", ""), *[scene.get("vo_en", "") for scene in scenes_candidate], candidate.get("conclusion_vo", "")]
                english_words = sum(spoken_word_count(part) for part in english_parts)
                pidgin_parts = [candidate.get("opening_pcm", ""), *[scene.get("vo_pcm", "") for scene in scenes_candidate], candidate.get("conclusion_pcm", "")]
                pidgin_words = sum(spoken_word_count(part) for part in pidgin_parts)
                minimum_words = target_words
                too_short = english_words < minimum_words or (
                    language_mode in {"both", "pcm"} and pidgin_words < minimum_words
                )
                if not too_short:
                    lesson = candidate
                    break
                last_error = f"narration too short (EN {english_words}/{minimum_words} words; PCM {pidgin_words}/{minimum_words} words)"
                length_instruction = (
                    f" The previous draft was too short. Expand the spoken narration to at least {minimum_words} words "
                    "in EACH requested language across opening, scenes and conclusion. Preserve lesson facts, "
                    "do not repeat sentences, and keep scene visual directions concise."
                )
            else:
                last_error = "incomplete scene fields"
                length_instruction = ""
            messages = [
                {"role": "system", "content": system_prompt + " IMPORTANT: Every scene MUST contain non-empty visual_direction and vo_en. When the requested output includes Nigerian Pidgin, every scene MUST also contain non-empty vo_pcm. Do not omit any required field. Return only complete JSON." + length_instruction},
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": raw if isinstance(raw, str) else json.dumps(candidate)},
                {"role": "user", "content": "Repair the JSON. Keep all useful content, fill every missing required field, and return the complete JSON object only."},
            ]
        except (TypeError, ValueError) as exc:
            last_error = exc
            messages = [
                {"role": "system", "content": system_prompt + " Return valid JSON only. Ensure every scene has complete required fields."},
                {"role": "user", "content": prompt},
            ]
        except Exception as exc:
            raise EducationalPromptError("The lesson planner is temporarily unavailable. Please try again.") from exc
    if lesson is None:
        if last_error and str(last_error).startswith("narration too short"):
            raise EducationalPromptError(
                "The lesson planner could not produce enough narration for the selected duration. "
                "Please try again; no credits have been charged."
            )
        if last_error == "incomplete scene fields":
            raise EducationalPromptError("The lesson planner returned an incomplete scene plan. Please try again.")
        raise EducationalPromptError("We couldn't complete the lesson plan this time. Please try Generate again; your prompt and settings are still saved.")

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
        if not visual.strip() or not narration.strip():
            raise EducationalPromptError("We couldn't complete one of the lesson scenes. Please try Generate again; your prompt and settings are still saved.")
        if language_mode in {"both", "pcm"} and not pidgin_narration.strip():
            raise EducationalPromptError("We couldn't prepare the Nigerian Pidgin narration. Please try Generate again; your prompt and settings are still saved.")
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
        "target_duration_minutes": target_duration_minutes,
    }
