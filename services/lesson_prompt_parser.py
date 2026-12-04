"""Convert ordinary lesson prompts into the existing Script Studio scene schema."""
import json
import re

SYSTEM_PROMPT = """You are Afrigen's instructional video lesson planner.
Convert the user's plain-language lesson brief into a complete production plan.
Return ONLY valid JSON with keys: course, lesson, master_prompt, sop, opening_vo,
conclusion_vo, scenes. scenes must contain 3-5 concise objects with keys:
scene_number (integer starting at 1), timing (string), title, visual_direction,
callout, vo_en, vo_pcm, source_basis, planned_duration (number).
Write concise, accurate English narration in vo_en AND a natural Nigerian Pidgin equivalent in vo_pcm for EVERY scene. Never leave vo_pcm empty and never write 'not supplied'. Keep both versions short enough for clear spoken delivery.
Keep the entire JSON response compact and below 850 output tokens. Use 3-5 scenes, short titles, one-sentence visual directions, very concise English and Pidgin narration for every scene, and brief callouts. Avoid verbose prose. Every scene needs a concrete visual_direction. Use practical demonstrations for physical procedures, close-up moving footage for mechanisms, and labelled diagrams for anatomy/components. For practical scenes, describe visible, sequential hand actions and the object being handled; avoid vague directions such as 'demonstrate proper handling'. For mechanisms, explain only the operation supported by the prompt. Do not assume a piston, motor type, or internal design unless the prompt establishes it. Treat the user's prompt as the sole source of technical truth. Preserve its terminology and level of detail. Do not add steps, tools, parts, mechanisms, causes, measurements, maintenance advice, safety specifications, or technical facts that the user did not state. A topic name is not permission to invent its procedure: if the prompt says 'guard calibration' but gives no calibration steps, show only the guard and the stated calibration topic; do not invent screws, tools, tension adjustments, or a sequence. If the prompt names a mechanism but does not explain how it works, use a labelled overview and say only what the prompt supports. For every scene, source_basis must be an exact, verbatim excerpt from the user's prompt that supports the scene's teaching content. If no exact support exists, omit that claim and keep the scene general. Never invent measurements, safety specifications, or facts not supplied by the user; describe uncertain details generally. Keep each scene focused on one teaching objective. Include an opening and conclusion narration.
The result must teach the supplied lesson, not merely advertise it. Do not mention
AI providers, models, APIs, or internal systems. No markdown fences or commentary."""

def _extract_json(text):
    value = (text or "").strip()
    value = re.sub(r"^\`\`\`(?:json)?\s*|\s*\`\`\`$", "", value, flags=re.I)
    start, end = value.find("{"), value.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Lesson planner returned no valid JSON object.")
    return json.loads(value[start:end + 1])

def generate_lesson_plan(prompt, user=None, language_mode="both"):
    from services.provider_manager import provider_manager
    language_mode = {"pidgin": "pcm", "nigerian_pidgin": "pcm", "english": "en"}.get(
        str(language_mode or "both").strip().lower(), str(language_mode or "both").strip().lower()
    )
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    language_rules = {
        "both": "Write concise English narration in vo_en AND its Nigerian Pidgin equivalent in vo_pcm for every scene.",
        "en": "Write concise English narration in vo_en for every scene. Leave vo_pcm empty; do not generate a second narration track.",
        "pcm": "Write concise Nigerian Pidgin narration in vo_pcm for every scene. Leave vo_en empty; do not generate a second narration track.",
    }[language_mode]
    system_prompt = SYSTEM_PROMPT.replace(
        "Write concise, accurate English narration in vo_en AND a natural Nigerian Pidgin equivalent in vo_pcm for EVERY scene. Never leave vo_pcm empty and never write 'not supplied'. Keep both versions short enough for clear spoken delivery.",
        language_rules,
    )
    response = provider_manager.generate_text(
        task_type="Audio Script",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": (prompt or "").strip()},
        ],
        user=user,
        max_tokens=1200 if language_mode == "both" else 900,
        temperature=0.2,
        response_format={"type": "json_object"},
    )
    try:
        data = _extract_json(response)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(
            "Afrigen received an incomplete lesson plan. Please tap Preview again; no video was generated."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError("Afrigen could not read the lesson plan. Please try Preview again.")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not 3 <= len(scenes) <= 12:
        raise ValueError("Afrigen could not create a complete lesson scene plan. Please refine the lesson prompt.")
    normalized = []
    for index, scene in enumerate(scenes, 1):
        if not isinstance(scene, dict):
            continue
        title = str(scene.get("title") or "").strip()
        visual = str(scene.get("visual_direction") or "").strip()
        narration = str(scene.get("vo_en") or "").strip()
        narration_pcm = str(scene.get("vo_pcm") or "").strip()
        source_basis = str(scene.get("source_basis") or "").strip()
        required_narration_missing = (
            (language_mode in {"both", "en"} and not narration)
            or (language_mode in {"both", "pcm"} and not narration_pcm)
        )
        normalize_source = lambda value: " ".join(str(value or "").split()).casefold()
        source_supported = bool(source_basis) and normalize_source(source_basis) in normalize_source(prompt)
        if not title or not visual or required_narration_missing or not source_supported:
            continue
        normalized.append({
            "scene_number": index,
            "timing": str(scene.get("timing") or ""),
            "title": title[:240],
            "visual_direction": visual[:3000],
            "callout": str(scene.get("callout") or "")[:1000],
            "vo_en": narration[:5000],
            "vo_pcm": narration_pcm[:3000],
            "source_basis": source_basis[:1200],
            "planned_duration": max(0.0, float(scene.get("planned_duration") or 0)),
        })
    if len(normalized) < 3:
        required = "English and Nigerian Pidgin" if language_mode == "both" else ("English" if language_mode == "en" else "Nigerian Pidgin")
        raise ValueError(f"Afrigen could not build three complete scenes with {required} narration grounded in the supplied lesson. Please preview again; your prompt has not been changed.")
    # Fail closed when common technical specifics are absent from the supplied lesson.
    unsupported_specifics = (
        "blade tension", "tension screw", "small tool", "piston", "armature",
        "alternating current", "oil application", "lubrication", "voltage",
        "rpm", "spring adjustment", "bearing adjustment",
    )
    source_text = (prompt or "").casefold()
    for scene in normalized:
        scene_text = " ".join(str(scene.get(key) or "") for key in ("title", "visual_direction", "vo_en", "vo_pcm")).casefold()
        invented = [term for term in unsupported_specifics if term in scene_text and term not in source_text]
        if invented:
            raise ValueError(
                "Afrigen detected technical details that are not in your lesson prompt "
                f"({', '.join(invented)}). Add those details to your source material or remove them, then preview again."
            )
    data["scenes"] = normalized
    data["language_mode"] = language_mode
    data["course"] = str(data.get("course") or "Instructional Training")[:300]
    data["lesson"] = str(data.get("lesson") or "Lesson")[:300]
    data["master_prompt"] = str(data.get("master_prompt") or prompt)[:5000]
    data["sop"] = str(data.get("sop") or "")[:5000]
    data["opening_vo"] = str(data.get("opening_vo") or "")[:3000]
    data["conclusion_vo"] = str(data.get("conclusion_vo") or "")[:3000]
    data["source_format"] = "plain_prompt"
    return data
