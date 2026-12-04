"""Convert ordinary lesson prompts into the existing Script Studio scene schema."""
import json
import re

SYSTEM_PROMPT = """You are Afrigen's instructional video lesson planner.
Convert the user's plain-language lesson brief into a complete production plan.
Return ONLY valid JSON with keys: course, lesson, master_prompt, sop, opening_vo,
conclusion_vo, scenes. scenes must contain 3-5 concise objects with keys:
scene_number (integer starting at 1), timing (string), title, visual_direction,
callout, vo_en, vo_pcm, planned_duration (number).
Write concise, accurate English narration in vo_en AND a natural Nigerian Pidgin equivalent in vo_pcm for EVERY scene. Never leave vo_pcm empty and never write 'not supplied'. Keep both versions short enough for clear spoken delivery.
Keep the entire JSON response compact and below 850 output tokens. Use 3-5 scenes, short titles, one-sentence visual directions, very concise English and Pidgin narration for every scene, and brief callouts. Avoid verbose prose. Every scene needs a concrete visual_direction. Use practical demonstrations for physical procedures, close-up moving footage for mechanisms, and labelled diagrams for anatomy/components. For practical scenes, describe visible, sequential hand actions and the object being handled; avoid vague directions such as 'demonstrate proper handling'. For mechanisms, explain only the operation supported by the prompt. Do not assume a piston, motor type, or internal design unless the prompt establishes it. Never invent measurements, safety specifications, or facts not supplied by the user; describe uncertain details generally. Keep each scene focused on one teaching objective. Include an opening and conclusion narration.
The result must teach the supplied lesson, not merely advertise it. Do not mention
AI providers, models, APIs, or internal systems. No markdown fences or commentary."""

def _extract_json(text):
    value = (text or "").strip()
    value = re.sub(r"^\`\`\`(?:json)?\s*|\s*\`\`\`$", "", value, flags=re.I)
    start, end = value.find("{"), value.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Lesson planner returned no valid JSON object.")
    return json.loads(value[start:end + 1])

def generate_lesson_plan(prompt, user=None):
    from services.provider_manager import provider_manager
    response = provider_manager.generate_text(
        task_type="Audio Script",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": (prompt or "").strip()},
        ],
        user=user,
        max_tokens=900,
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
        if not title or not visual or not narration or not narration_pcm:
            continue
        normalized.append({
            "scene_number": index,
            "timing": str(scene.get("timing") or ""),
            "title": title[:240],
            "visual_direction": visual[:3000],
            "callout": str(scene.get("callout") or "")[:1000],
            "vo_en": narration[:5000],
            "vo_pcm": narration_pcm[:3000],
            "planned_duration": max(0.0, float(scene.get("planned_duration") or 0)),
        })
    if len(normalized) < 3:
        raise ValueError("Afrigen could not generate complete English and Nigerian Pidgin narration for every scene. Please try again.")
    data["scenes"] = normalized
    data["course"] = str(data.get("course") or "Instructional Training")[:300]
    data["lesson"] = str(data.get("lesson") or "Lesson")[:300]
    data["master_prompt"] = str(data.get("master_prompt") or prompt)[:5000]
    data["sop"] = str(data.get("sop") or "")[:5000]
    data["opening_vo"] = str(data.get("opening_vo") or "")[:3000]
    data["conclusion_vo"] = str(data.get("conclusion_vo") or "")[:3000]
    data["source_format"] = "plain_prompt"
    return data
