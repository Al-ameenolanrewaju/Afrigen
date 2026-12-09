"""Turn a single learner prompt into the existing Script Studio production format.

This module is strictly isolated to Educational Video. It uses a low-cost
language model (defaulting to Groq `openai/gpt-oss-20b`, ~$0.17/1M input and
~$0.36/1M output tokens) without altering models or routing used by any other
Afrigen service. It never silently switches to an expensive model.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from flask import has_app_context

from services.instructional_video import parse_production_script

logger = logging.getLogger(__name__)


class EducationalPromptError(ValueError):
    """A prompt could not be converted into a safe production script."""


MAX_PROMPT_LENGTH = 4000
MAX_SCRIPT_LENGTH = 50000
TIMEOUT = (10, 90)

# Isolated low-cost Educational Video LLM defaults (never read shared GROQ_MODEL).
EDUCATIONAL_PRIMARY_MODEL = "openai/gpt-oss-20b"
EDUCATIONAL_EXPENSIVE_MODEL_DENYLIST = frozenset({
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "claude-sonnet-4-5",
    "claude-opus-4-5",
    "gpt-4o",
    "gemini-2.5-pro",
})

# Verified USD per 1M tokens for Educational Video cost estimation.
EDUCATIONAL_LLM_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "openai/gpt-oss-20b": (0.17, 0.36),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "allam-2-7b": (0.10, 0.20),
}


def get_educational_llm_config() -> Dict[str, Optional[str]]:
    """Return the isolated Educational Video LLM configuration."""
    primary = (os.environ.get("EDUCATIONAL_SCRIPT_MODEL") or EDUCATIONAL_PRIMARY_MODEL).strip()
    fallback_provider = (os.environ.get("EDUCATIONAL_SCRIPT_FALLBACK_PROVIDER") or "").strip().lower() or None
    fallback_model = (os.environ.get("EDUCATIONAL_SCRIPT_FALLBACK_MODEL") or "").strip() or None
    return {
        "primary_provider": "groq",
        "primary_model": primary,
        "fallback_provider": fallback_provider,
        "fallback_model": fallback_model,
    }


def estimate_educational_llm_cost_usd(model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimate Educational Video LLM cost in USD from token counts."""
    in_rate, out_rate = EDUCATIONAL_LLM_PRICING_PER_1M.get(
        (model_id or "").strip().lower(),
        (0.17, 0.36),
    )
    cost = ((max(0, int(prompt_tokens)) / 1_000_000.0) * in_rate) + (
        (max(0, int(completion_tokens)) / 1_000_000.0) * out_rate
    )
    return round(cost, 6)


def record_educational_ai_usage(
    *,
    task_type: str,
    provider: str,
    model_id: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    estimated_cost_usd: Optional[float] = None,
    status: str = "success",
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Log model and token consumption exclusively for Educational Video."""
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    t_tok = max(p_tok + c_tok, int(total_tokens or 0))
    if estimated_cost_usd is None:
        estimated_cost_usd = estimate_educational_llm_cost_usd(model_id, p_tok, c_tok)

    logger.info(
        "[EducationalVideoLLM] task=%s provider=%s model=%s status=%s "
        "prompt_tokens=%s completion_tokens=%s total_tokens=%s est_usd=%.6f",
        task_type,
        provider,
        model_id,
        status,
        p_tok,
        c_tok,
        t_tok,
        estimated_cost_usd,
    )
    if not has_app_context():
        return
    try:
        from models import EduAIUsageLog, db

        db.session.add(EduAIUsageLog(
            user_id=user_id,
            project_id=project_id,
            scene_id=scene_id,
            task_type=task_type[:80],
            provider=provider[:40],
            model_id=model_id[:160],
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            estimated_cost_usd=float(estimated_cost_usd),
            status=status[:30],
            metadata_json=json.dumps(metadata) if metadata else None,
        ))
        db.session.commit()
    except Exception:
        try:
            from models import db
            db.session.rollback()
        except Exception:
            pass
        logger.debug("Could not persist EduAIUsageLog entry", exc_info=True)


def _select_educational_groq_models(adapter: Any, configured_model: str) -> List[Optional[str]]:
    """Select only low-cost Groq models for Educational Video.

    Never silently falls back to expensive models (`openai/gpt-oss-120b`,
    `qwen/qwen3.8-27b`, etc.). Preserves custom/test adapter discovery hooks.
    """
    from services.provider_manager import GroqAdapter

    if type(adapter) is not GroqAdapter:
        if hasattr(adapter, "_get_model_candidates"):
            return list(adapter._get_model_candidates(preferred=(configured_model,) if configured_model else ()))
        return [configured_model or None]

    target = (configured_model or EDUCATIONAL_PRIMARY_MODEL).strip()
    explicit_override = bool((os.environ.get("EDUCATIONAL_SCRIPT_MODEL") or "").strip())

    if hasattr(adapter, "_get_model_candidates"):
        try:
            live_candidates = list(adapter._get_model_candidates(preferred=(target,)))
        except Exception:
            return [target]
        allowed = []
        for candidate in live_candidates:
            lowered = str(candidate).strip().lower()
            if not explicit_override and lowered in EDUCATIONAL_EXPENSIVE_MODEL_DENYLIST:
                continue
            if (candidate == target or (explicit_override and candidate == configured_model)) and candidate not in allowed:
                allowed.append(candidate)
        if allowed:
            return allowed
        if target in live_candidates:
            return [target]
    return [target]


def call_educational_groq_chat(
    *,
    adapter: Any,
    messages: List[Dict[str, str]],
    model: Optional[str],
    temperature: float = 0.3,
    max_tokens: int = 3600,
    response_format: Optional[Dict[str, Any]] = None,
    task_type: str = "script_generation",
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
) -> str:
    """Execute an Educational Video LLM call and record token usage."""
    from services.provider_manager import GroqAdapter

    if type(adapter) is GroqAdapter:
        chosen_model = (model or EDUCATIONAL_PRIMARY_MODEL).strip()
        client = adapter._get_client()
        req_args: Dict[str, Any] = {
            "model": chosen_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if "gpt-oss" in chosen_model.lower():
            req_args["reasoning_effort"] = "low"
        if response_format:
            req_args["response_format"] = response_format
        try:
            response = client.chat.completions.create(**req_args)
        except Exception as api_exc:
            err_lower = str(api_exc).lower()
            if "json_validate_failed" in err_lower and "response_format" in req_args:
                req_args.pop("response_format", None)
                response = client.chat.completions.create(**req_args)
            elif "reasoning_effort" in err_lower and "reasoning_effort" in req_args:
                req_args.pop("reasoning_effort", None)
                response = client.chat.completions.create(**req_args)
            else:
                raise
        choice = response.choices[0]
        content = choice.message.content or ""
        usage = getattr(response, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        t_tok = int(getattr(usage, "total_tokens", 0) or (p_tok + c_tok))
        record_educational_ai_usage(
            task_type=task_type,
            provider="groq",
            model_id=chosen_model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            status="success",
            user_id=user_id,
            project_id=project_id,
            scene_id=scene_id,
        )
        if getattr(choice, "finish_reason", None) == "length":
            if len(content.strip()) > 20:
                return content.strip()
            raise RuntimeError("AI response was truncated due to max_tokens limit.")
        return content

    # Test/mock adapter path: keep exact generate() contract and log approximate usage.
    raw = adapter.generate(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        **({"response_format": response_format} if response_format else {}),
    )
    approx_in = sum(len(str(m.get("content") or "").split()) for m in messages)
    approx_out = len(str(raw or "").split())
    record_educational_ai_usage(
        task_type=task_type,
        provider="groq_adapter",
        model_id=str(model or EDUCATIONAL_PRIMARY_MODEL),
        prompt_tokens=approx_in,
        completion_tokens=approx_out,
        total_tokens=approx_in + approx_out,
        status="success",
        user_id=user_id,
        project_id=project_id,
        scene_id=scene_id,
    )
    return raw


def _call_explicit_educational_fallback(
    messages: List[Dict[str, str]],
    *,
    temperature: float,
    max_tokens: int,
    response_format: Optional[Dict[str, Any]],
    task_type: str,
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
) -> Optional[str]:
    """Use an explicitly configured low-cost fallback only if opted in by config."""
    cfg = get_educational_llm_config()
    fb_provider = cfg.get("fallback_provider")
    fb_model = cfg.get("fallback_model")
    if not fb_provider or not fb_model:
        return None
    if fb_model.lower() in EDUCATIONAL_EXPENSIVE_MODEL_DENYLIST:
        logger.warning("Blocked expensive Educational Video fallback model: %s", fb_model)
        return None

    if fb_provider == "gemini":
        from services.provider_manager import GeminiAdapter
        gemini = GeminiAdapter()
        if not gemini.is_enabled:
            return None
        raw = gemini.generate(
            messages,
            model=fb_model,
            temperature=temperature,
            max_tokens=max_tokens,
            **({"response_format": response_format} if response_format else {}),
        )
        approx_in = sum(len(str(m.get("content") or "").split()) for m in messages)
        approx_out = len(str(raw or "").split())
        record_educational_ai_usage(
            task_type=task_type,
            provider="gemini",
            model_id=fb_model,
            prompt_tokens=approx_in,
            completion_tokens=approx_out,
            total_tokens=approx_in + approx_out,
            status="fallback_success",
            user_id=user_id,
            project_id=project_id,
            scene_id=scene_id,
        )
        return raw
    return None


def _spoken_word_count(value: Any) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", str(value or "")))


def generate_educational_script(
    prompt: str,
    adapter=None,
    language_mode: str = "both",
    target_duration_minutes: int = 3,
    user_id: Optional[int] = None,
) -> dict:
    prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()
    if not prompt:
        raise EducationalPromptError("Paste a topic or learning prompt to continue.")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise EducationalPromptError("Keep your prompt under 4,000 characters.")

    try:
        target_duration_minutes = int(target_duration_minutes)
    except (TypeError, ValueError):
        target_duration_minutes = 3
    if target_duration_minutes < 1 or target_duration_minutes > 30:
        raise EducationalPromptError("Choose a video duration between 1 and 30 minutes.")

    target_words = target_duration_minutes * 220
    from services.provider_manager import GroqAdapter

    adapter = adapter or GroqAdapter()
    if not adapter.is_enabled:
        raise EducationalPromptError("Educational video generation is temporarily unavailable. Please try again later.")

    cfg = get_educational_llm_config()
    model = cfg["primary_model"] or EDUCATIONAL_PRIMARY_MODEL

    per_scene_min = max(45, (target_words // 4) + 5)
    pidgin_rule = (
        f"Provide accurate, natural Nigerian Pidgin narration in opening_pcm, each scene's vo_pcm (at least {per_scene_min} words per scene), and conclusion_pcm matching English without adding facts. "
        if language_mode in {"both", "pcm"}
        else "Set vo_pcm to an empty string when English-only is requested. "
    )
    json_keys = (
        "course, lesson, opening_vo, opening_pcm, scenes, conclusion_vo, conclusion_pcm"
        if language_mode in {"both", "pcm"}
        else "course, lesson, opening_vo, scenes, conclusion_vo"
    )
    system_prompt = (
        "You are an expert educational instructional designer. Convert the topic into a factual, engaging lesson script. "
        f"Return ONLY valid JSON with keys: {json_keys}. "
        "scenes must be 4 to 7 objects, each with: title, media_type ('image' or 'video'), visual_direction, callout, vo_en, vo_pcm. "
        "Set media_type='video' ONLY for human activities, live demonstrations, machinery/processes, or environmental/historical motion; "
        "set media_type='image' for equations, charts, diagrams, illustrations, or static explanations. "
        "Keep visual_direction concise, concrete, and free of on-screen text requests. "
        "Do not invent statistics, citations, or facts. "
        f"{pidgin_rule}"
        f"TARGET LENGTH: {target_duration_minutes} minute(s). Write at least {per_scene_min} spoken English words in EACH scene's vo_en "
        f"(>= {target_words} English words total across opening_vo, scenes vo_en, and conclusion_vo, ~220 words/min). "
        "Explain concepts clearly with concrete examples rather than repeating phrases."
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    lesson = None
    last_error = None
    model_candidates = _select_educational_groq_models(adapter, model)
    # Scale output token budget to duration with enough headroom for reasoning + JSON.
    max_output_tokens = min(6500, max(4000, int(target_words * 4.8) + 1200))

    for attempt in range(2):
        raw = None
        rate_limit_error = None
        model_errors = []
        for candidate_model in model_candidates:
            try:
                raw = call_educational_groq_chat(
                    adapter=adapter,
                    messages=messages,
                    model=candidate_model,
                    temperature=0.25 if attempt else 0.35,
                    max_tokens=max_output_tokens,
                    response_format={"type": "json_object"},
                    task_type="script_generation" if attempt == 0 else "script_repair",
                    user_id=user_id,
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
            raw = _call_explicit_educational_fallback(
                messages,
                temperature=0.25 if attempt else 0.35,
                max_tokens=max_output_tokens,
                response_format={"type": "json_object"},
                task_type="script_generation_fallback",
                user_id=user_id,
            )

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
            clean_raw = (raw or "").strip()
            if "```json" in clean_raw:
                clean_raw = clean_raw.split("```json", 1)[1].split("```", 1)[0].strip()
            elif clean_raw.startswith("```"):
                clean_raw = clean_raw.split("```", 1)[1].rsplit("```", 1)[0].strip()
            candidate = json.loads(clean_raw)
            scenes_candidate = candidate.get("scenes") if isinstance(candidate, dict) else None
            complete = isinstance(scenes_candidate, list) and 4 <= len(scenes_candidate) <= 7
            missing_indices: List[int] = []
            if complete:
                for idx, item in enumerate(scenes_candidate):
                    if not isinstance(item, dict) or not str(item.get("visual_direction") or "").strip() or not str(item.get("vo_en") or "").strip():
                        complete = False
                        missing_indices.append(idx)
                    elif language_mode in {"both", "pcm"} and not str(item.get("vo_pcm") or "").strip():
                        complete = False
                        missing_indices.append(idx)

            if complete:
                english_parts = [candidate.get("opening_vo", ""), *[scene.get("vo_en", "") for scene in scenes_candidate], candidate.get("conclusion_vo", "")]
                english_words = sum(_spoken_word_count(part) for part in english_parts)
                pidgin_parts = [candidate.get("opening_pcm", ""), *[scene.get("vo_pcm", "") for scene in scenes_candidate], candidate.get("conclusion_pcm", "")]
                pidgin_words = sum(_spoken_word_count(part) for part in pidgin_parts)
                minimum_words = target_words
                too_short = english_words < minimum_words or (
                    language_mode in {"both", "pcm"} and pidgin_words < minimum_words
                )
                if not too_short:
                    lesson = candidate
                    break
                last_error = f"narration too short (EN {english_words}/{minimum_words} words; PCM {pidgin_words}/{minimum_words} words)"
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": raw if isinstance(raw, str) else json.dumps(candidate)},
                    {
                        "role": "user",
                        "content": (
                            f"Expand narration to at least {minimum_words} words in each requested language across opening, scenes, and conclusion. "
                            "Keep existing scene structure and concise visual_direction. Return complete JSON only."
                        ),
                    },
                ]
            else:
                last_error = "incomplete scene fields"
                # Repair only the 1-2 missing scenes instead of regenerating the full script.
                from services.provider_manager import GroqAdapter as _RealGroqAdapter
                if (
                    type(adapter) is _RealGroqAdapter
                    and isinstance(scenes_candidate, list)
                    and 4 <= len(scenes_candidate) <= 7
                    and 0 < len(missing_indices) <= 2
                    and attempt == 0
                ):
                    repaired_all = True
                    for m_idx in missing_indices:
                        try:
                            repaired_scene = regenerate_single_educational_scene(
                                scene_data=scenes_candidate[m_idx] if isinstance(scenes_candidate[m_idx], dict) else {},
                                lesson_context={
                                    "course": candidate.get("course") or "",
                                    "lesson": candidate.get("lesson") or prompt[:120],
                                    "scene_number": m_idx + 1,
                                },
                                correction_note="Fill missing visual_direction, vo_en, and vo_pcm fields for this scene.",
                                adapter=adapter,
                                language_mode=language_mode,
                                user_id=user_id,
                            )
                            scenes_candidate[m_idx] = repaired_scene
                        except Exception:
                            repaired_all = False
                            break
                    if repaired_all:
                        candidate["scenes"] = scenes_candidate
                        english_parts = [candidate.get("opening_vo", ""), *[sc.get("vo_en", "") for sc in scenes_candidate], candidate.get("conclusion_vo", "")]
                        pidgin_parts = [candidate.get("opening_pcm", ""), *[sc.get("vo_pcm", "") for sc in scenes_candidate], candidate.get("conclusion_pcm", "")]
                        en_words = sum(_spoken_word_count(part) for part in english_parts)
                        pcm_words = sum(_spoken_word_count(part) for part in pidgin_parts)
                        if en_words >= target_words and (language_mode not in {"both", "pcm"} or pcm_words >= target_words):
                            lesson = candidate
                            break
                messages = [
                    {"role": "system", "content": system_prompt + " Ensure every scene has visual_direction, vo_en, and required vo_pcm."},
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": raw if isinstance(raw, str) else json.dumps(candidate)},
                    {"role": "user", "content": "Repair only the missing fields and return complete JSON only."},
                ]
        except (TypeError, ValueError) as exc:
            last_error = exc
            messages = [
                {"role": "system", "content": system_prompt + " Return valid JSON only."},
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
    scene_media_hints: Dict[int, str] = {}
    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise EducationalPromptError("The lesson planner returned an invalid scene.")
        title = str(scene.get("title") or f"Lesson section {index}")[:180]
        visual = str(scene.get("visual_direction") or "")[:900]
        callout = str(scene.get("callout") or "")[:260]
        narration = str(scene.get("vo_en") or "")[:2600]
        pidgin_narration = str(scene.get("vo_pcm") or "")[:2600]
        media_hint = str(scene.get("media_type") or "").strip().lower()
        if media_hint in {"image", "video"}:
            scene_media_hints[index] = media_hint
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
        "scene_media_hints": scene_media_hints,
        "model_used": model,
    }


def regenerate_single_educational_scene(
    scene_data: Dict[str, Any],
    lesson_context: Dict[str, Any],
    correction_note: str = "",
    adapter=None,
    language_mode: str = "both",
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Regenerate or repair ONE educational scene without regenerating the full script."""
    from services.provider_manager import GroqAdapter

    adapter = adapter or GroqAdapter()
    if not getattr(adapter, "is_enabled", False):
        raise EducationalPromptError("Educational scene planner is temporarily unavailable.")

    cfg = get_educational_llm_config()
    model = cfg["primary_model"] or EDUCATIONAL_PRIMARY_MODEL
    model_candidates = _select_educational_groq_models(adapter, model)

    pidgin_req = (
        "Provide accurate Nigerian Pidgin in vo_pcm matching vo_en."
        if language_mode in {"both", "pcm"}
        else "Keep vo_pcm empty."
    )
    system_prompt = (
        "Repair or refine ONE educational video scene. Return ONLY valid JSON with keys: "
        "title, media_type ('image'|'video'), visual_direction, callout, vo_en, vo_pcm. "
        f"{pidgin_req} Keep visual_direction concrete and free of text requests."
    )
    user_payload = {
        "course": str(lesson_context.get("course") or "")[:160],
        "lesson": str(lesson_context.get("lesson") or "")[:180],
        "scene_number": lesson_context.get("scene_number") or 1,
        "existing_scene": {
            "title": str(scene_data.get("title") or "")[:180],
            "visual_direction": str(scene_data.get("visual_direction") or "")[:500],
            "callout": str(scene_data.get("callout") or "")[:200],
            "vo_en": str(scene_data.get("vo_en") or "")[:1200],
            "vo_pcm": str(scene_data.get("vo_pcm") or "")[:1200],
        },
        "correction_note": str(correction_note or "Ensure all required fields are complete and clear.")[:400],
    }
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload)},
    ]

    last_exc = None
    for candidate_model in model_candidates:
        try:
            raw = call_educational_groq_chat(
                adapter=adapter,
                messages=messages,
                model=candidate_model,
                temperature=0.25,
                max_tokens=1100,
                response_format={"type": "json_object"},
                task_type="scene_repair",
                user_id=user_id,
                project_id=project_id,
                scene_id=scene_id,
            )
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("Scene repair returned non-object JSON.")
            if not str(parsed.get("visual_direction") or "").strip() or not str(parsed.get("vo_en") or "").strip():
                raise ValueError("Scene repair missing required fields.")
            if language_mode in {"both", "pcm"} and not str(parsed.get("vo_pcm") or "").strip():
                raise ValueError("Scene repair missing vo_pcm.")
            return parsed
        except Exception as exc:
            last_exc = exc
            continue
    raise EducationalPromptError("Could not repair this educational scene.") from last_exc
