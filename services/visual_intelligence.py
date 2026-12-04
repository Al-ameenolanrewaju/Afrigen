"""Lesson-aware visual planning and safe scene asset selection.

This module deliberately separates planning from providers. Stock-library and
FAL adapters are injected by the caller, making it possible to test the
selection policy without network access or paid generation.
"""
from __future__ import annotations

import re
import os
import time
import requests
from typing import Any, Callable, Dict, Iterable, List, Optional


# Canonical actions and common inflections/synonyms. Keep these conservative:
# a clip is suitable only when every required action is evidenced by its tags.
_ACTIONS = (
    ("loosen", r"\bloosen(?:s|ed|ing)?\b"),
    ("tighten", r"\btighten(?:s|ed|ing)?\b"),
    ("align", r"\balign(?:s|ed|ment|ing)?\b"),
    ("position", r"\bposition(?:s|ed|ing)?\b"),
    ("attach", r"\battach(?:es|ed|ing)?\b"),
    ("detach", r"\bdetach(?:es|ed|ing)?\b"),
    ("remove", r"\bremov(?:e|es|ed|ing)\b"),
    ("install", r"\binstall(?:s|ed|ing)?\b"),
    ("adjust", r"\badjust(?:s|ed|ment|ing)?\b"),
    ("rotate", r"\brotat(?:e|es|ed|ing)\b"),
    ("turn", r"\bturn(?:s|ed|ing)?\b"),
    ("calibrate", r"\bcalibrat(?:e|es|ed|ion|ing)\b"),
    ("measure", r"\bmeasur(?:e|es|ed|ing|ement)\b"),
    ("test", r"\btest(?:s|ed|ing)?\b"),
    ("cut", r"\bcut(?:s|ting)?\b"),
    ("trim", r"\btrim(?:s|med|ming)?\b"),
    ("blend", r"\bblend(?:s|ed|ing)?\b"),
    ("assemble", r"\bassembl(?:e|es|ed|ing)\b"),
    ("disassemble", r"\bdisassembl(?:e|es|ed|ing)\b"),
    ("cycle", r"\bcycl(?:e|es|ed|ing)\b"),
    ("insert", r"\binsert(?:s|ed|ing)?\b"),
    ("replace", r"\breplac(?:e|es|ed|ing)\b"),
    ("press", r"\bpress(?:es|ed|ing)?\b"),
    ("slide", r"\bslid(?:e|es|ing)\b"),
    ("connect", r"\bconnect(?:s|ed|ing)?\b"),
    ("disconnect", r"\bdisconnect(?:s|ed|ing)?\b"),
    ("screw", r"\bscrew(?:s|ed|ing)?\b"),
    ("unscrew", r"\bunscrew(?:s|ed|ing)?\b"),
    ("demonstrate", r"\bdemonstrat(?:e|es|ed|ing|ion)\b"),
)
_ACTION_REGEX = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _ACTIONS]

_ACTION_TAG_ALIASES = {
    "loosen": ("loosen", "unscrew", "slacken"),
    "tighten": ("tighten", "screw", "fasten"),
    "align": ("align", "alignment"),
    "position": ("position", "place", "placement"),
    "attach": ("attach", "connect", "fit"),
    "detach": ("detach", "disconnect", "remove"),
    "remove": ("remove", "take apart", "detach"),
    "install": ("install", "fit", "mount"),
    "adjust": ("adjust", "adjustment"),
    "rotate": ("rotate", "rotation", "turn"),
    "turn": ("turn", "rotate", "twist"),
    "calibrate": ("calibrate", "calibration"),
    "measure": ("measure", "measurement"),
    "test": ("test", "testing"),
    "cut": ("cut", "cutting"),
    "trim": ("trim", "trimming"),
    "blend": ("blend", "blending"),
    "assemble": ("assemble", "assembly"),
    "disassemble": ("disassemble", "take apart"),
    "cycle": ("cycle", "cycling"),
    "insert": ("insert", "insertion"),
    "replace": ("replace", "replacement"),
    "press": ("press", "pressing"),
    "slide": ("slide", "sliding"),
    "connect": ("connect", "connection"),
    "disconnect": ("disconnect", "disconnection"),
    "screw": ("screw", "screws", "screwing"),
    "unscrew": ("unscrew", "unscrews", "unscrewing"),
    "demonstrate": ("demonstrate", "demonstration"),
}

_GENERIC_SUBJECT_TERMS = {
    "show", "showing", "scene", "closeup", "close", "shot", "video",
    "visual", "lesson", "practical", "demonstrate", "demonstration",
    "correct", "actual", "realistic", "using", "with", "from", "this",
    "that", "step", "steps", "procedure", "action", "actions",
}


_CAMERA_DIRECTION_PATTERNS = (
    re.compile(r"\b(?:rotating|rotated|rotate|rotation)\s+(?:camera|shot|view|angle)\b", re.IGNORECASE),
    re.compile(r"\b(?:camera|shot|view|angle)\s+(?:rotates|rotating|rotation)\b", re.IGNORECASE),
    re.compile(r"\b(?:pan|panning|zoom|zooming|tracking)\s+(?:shot|camera|view|movement)\b", re.IGNORECASE),
)


def _scene_text(scene: Dict[str, Any]) -> str:
    text = " ".join(str(scene.get(key) or "") for key in ("title", "visual_direction", "vo_en", "vo_pcm")).strip()
    for pattern in _CAMERA_DIRECTION_PATTERNS:
        text = pattern.sub(" ", text)
    return text


def _actions_for_scene(scene: Dict[str, Any]) -> List[str]:
    text = _scene_text(scene)
    return [name for name, pattern in _ACTION_REGEX if pattern.search(text)]


def _visual_type(scene: Dict[str, Any], actions: List[str]) -> str:
    text = _scene_text(scene).lower()
    if actions:
        return "practical_demonstration"
    if any(term in text for term in ("motor", "electromagnetic", "mechanism", "how it works", "internal")):
        return "mechanism_animation"
    if any(term in text for term in ("anatomy", "parts", "components", "identify", "comparison", "versus")):
        return "labelled_diagram"
    return "real_world_footage"


def build_visual_intelligence_plan(parsed_script: Dict[str, Any]) -> Dict[str, Any]:
    """Create explicit visual requirements for every parsed lesson scene."""
    scenes = parsed_script.get("scenes") or []
    planned = []
    for index, scene in enumerate(scenes, start=1):
        actions = _actions_for_scene(scene)
        scene_number = int(scene.get("scene_number") or index)
        title = str(scene.get("title") or f"Scene {scene_number}").strip()
        direction = str(scene.get("visual_direction") or title).strip()
        visual_type = _visual_type(scene, actions)
        query_terms = [parsed_script.get("course", ""), parsed_script.get("lesson", ""), title, direction]
        search_query = " ".join(str(term).strip() for term in query_terms if term)
        planned.append({
            "scene_number": scene_number,
            "title": title,
            "visual_type": visual_type,
            "required_actions": actions,
            "visual_brief": direction,
            "stock_search_query": search_query[:500],
            "fallback_duration_seconds": 2 if visual_type == "practical_demonstration" else 0,
            "source_priority": ["uploaded", "approved_stock", "generated_fallback"],
            "requires_motion": visual_type == "practical_demonstration",
        })
    return {
        "version": 1,
        "course": str(parsed_script.get("course") or ""),
        "lesson": str(parsed_script.get("lesson") or ""),
        "requires_practical_visuals": any(item["requires_motion"] for item in planned),
        "scenes": planned,
    }


def build_action_clip_prompt(scene_plan: Dict[str, Any]) -> str:
    """Describe only the missing physical action; keep generated clips concise."""
    actions = ", ".join(scene_plan.get("required_actions") or []) or "the demonstrated procedure"
    return (
        f"Create a realistic instructional close-up showing: {scene_plan.get('visual_brief') or scene_plan.get('title')}. "
        f"The visible action must clearly include {actions}. Show an adult instructor's hands, "
        "the correct tool, the contact point, and the complete physical movement in the correct order. "
        "Use mechanically plausible equipment, stable framing, natural motion, and a clean training workspace. "
        "One continuous practical action only; no talking head, slideshow, text, labels, logos, or watermark."
    )


def validate_paid_scene_approval(
    approval: Any, *, job_id: int, user_id: int, scene_number: int,
    provider_model: str, duration_seconds: int, estimated_cost_usd: float,
    now: Optional[float] = None,
) -> bool:
    """Fail-closed validation for a server-loaded, one-scene paid approval."""
    if not isinstance(approval, dict):
        return False
    try:
        expires_at = float(approval.get("expires_at") or 0)
        max_cost = float(approval.get("max_provider_cost_usd"))
        approved_duration = int(approval.get("duration_seconds"))
        approved_scene = int(approval.get("scene_number"))
        approved_job = int(approval.get("job_id"))
        approved_user = int(approval.get("user_id"))
        requested_duration = int(duration_seconds)
        estimated_cost = float(estimated_cost_usd)
        expected_job = int(job_id)
        expected_user = int(user_id)
        expected_scene = int(scene_number)
        current_time = float(now if now is not None else time.time())
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        approval.get("status") == "approved"
        and approval.get("approval_id") and approval.get("approved_by")
        and approval.get("consumed") is False
        and approval.get("billing_status", "not_reserved") == "not_reserved"
        and approved_job == expected_job and approved_user == expected_user
        and approved_scene == expected_scene
        and approval.get("provider_model") == str(provider_model)
        and approved_duration == 5 and requested_duration == 5
        and estimated_cost >= 0 and max_cost >= estimated_cost
        and expires_at > current_time
    )


def _tag_has_action(tags: str, action: str) -> bool:
    aliases = _ACTION_TAG_ALIASES.get(action, (action,))
    return any(re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", tags) for alias in aliases)


def _stock_candidate_matches(tags: str, scene_plan: Dict[str, Any]) -> bool:
    required_actions = [str(x).lower() for x in (scene_plan.get("required_actions") or [])]
    if required_actions and not all(_tag_has_action(tags, action) for action in required_actions):
        return False
    scene_text = " ".join(str(scene_plan.get(k) or "") for k in ("title", "visual_brief")).lower()
    subject_terms = {term for term in re.findall(r"[a-z]{4,}", scene_text) if term not in _GENERIC_SUBJECT_TERMS}
    if subject_terms and not any(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", tags) for term in subject_terms):
        return False
    return bool(required_actions or subject_terms)


def pixabay_stock_video_search(
    query: str, scene_plan: Dict[str, Any], *,
    cache: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Search Pixabay videos; mark suitable only on complete action and subject matches."""
    api_key = (os.environ.get("PIXABAY_API_KEY") or "").strip()
    if not api_key:
        return []
    clean_query = re.sub(r"[^a-zA-Z0-9 ]+", " ", str(query or "")).strip()[:100]
    if not clean_query:
        return []
    cache = cache if isinstance(cache, dict) else {}
    timestamp = float(now if now is not None else time.time())
    cached = cache.get(clean_query)
    if isinstance(cached, dict) and timestamp - float(cached.get("cached_at") or 0) < 86400:
        return list(cached.get("candidates") or [])
    try:
        response = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": api_key, "q": clean_query, "safesearch": "true", "per_page": 12},
            timeout=(10, 25),
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        return []
    candidates = []
    for hit in payload.get("hits") or []:
        tags = str(hit.get("tags") or "").lower()
        variants = hit.get("videos") or {}
        variant = variants.get("large") or variants.get("medium") or variants.get("small") or {}
        url, page_url = variant.get("url"), hit.get("pageURL")
        if not url or not page_url or not url.startswith("https://") or not page_url.startswith("https://"):
            continue
        candidates.append({
            "url": url, "source_url": page_url,
            "license": "Pixabay Content License",
            "author": str(hit.get("user") or ""),
            "asset_id": str(hit.get("id") or ""), "tags": tags,
            "width": int(variant.get("width") or 0),
            "height": int(variant.get("height") or 0),
            "duration": int(hit.get("duration") or 0),
            "suitable": _stock_candidate_matches(tags, scene_plan),
        })
    cache[clean_query] = {"cached_at": timestamp, "candidates": candidates}
    return candidates


def _licensed_stock_asset(candidate: Any) -> bool:
    """Require source URL, licence metadata, and a positive suitability decision."""
    if not isinstance(candidate, dict) or not candidate.get("url"):
        return False
    licence = candidate.get("license") or candidate.get("licence")
    source_url = candidate.get("source_url") or candidate.get("page_url")
    return bool(licence and source_url and candidate.get("suitable") is True)


def resolve_scene_visual(
    scene_plan: Dict[str, Any], *,
    uploaded_assets: Optional[Dict[int, Dict[str, Any]]] = None,
    stock_search: Optional[Callable[[str, Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
    fal_generate: Optional[Callable[[str, int], Dict[str, Any]]] = None,
    allow_paid_generation: bool = False, credits_approved: bool = False,
    paid_approval: Optional[Dict[str, Any]] = None,
    job_id: Optional[int] = None, user_id: Optional[int] = None,
    provider_model: Optional[str] = None, estimated_cost_usd: Optional[float] = None,
) -> Dict[str, Any]:
    """Select uploaded > verified licensed stock > explicitly approved generation."""
    number = int(scene_plan.get("scene_number") or 0)
    uploaded = (uploaded_assets or {}).get(number)
    if isinstance(uploaded, dict) and uploaded.get("url"):
        uploaded_is_video = uploaded.get("kind") == "video" or uploaded.get("is_video") is True
        if not scene_plan.get("requires_motion") or uploaded_is_video:
            return {"status": "selected", "source": "uploaded", "asset": uploaded, "scene_number": number}
    if stock_search:
        try:
            candidates = stock_search(str(scene_plan.get("stock_search_query") or ""), scene_plan) or []
            for candidate in candidates:
                if _licensed_stock_asset(candidate):
                    return {"status": "selected", "source": "approved_stock", "asset": candidate, "scene_number": number}
        except Exception:
            pass
    approval_valid = validate_paid_scene_approval(
        paid_approval, job_id=job_id, user_id=user_id, scene_number=number,
        provider_model=provider_model or "", duration_seconds=5,
        estimated_cost_usd=estimated_cost_usd if estimated_cost_usd is not None else -1,
    )
    if allow_paid_generation and credits_approved and approval_valid and fal_generate:
        try:
            result = fal_generate(build_action_clip_prompt(scene_plan), 5)
            if isinstance(result, dict) and result.get("success") and (result.get("url") or result.get("video_url")):
                return {"status": "selected", "source": "generated_fallback", "asset": result, "provider_duration_seconds": 5, "duration_seconds": 2, "trim_to_seconds": 2, "scene_number": number}
        except Exception:
            pass
    return {"status": "missing", "source": None, "scene_number": number, "reason": "No suitable real footage was found; paid generation was not approved or did not complete."}
